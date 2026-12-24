"""
author: Etienne Wallet

This module contains derived classes from api or proxy providers
"""

from configparser import NoOptionError, NoSectionError
import logging
from time import sleep

from multiversx_sdk import (
    AccountStorage,
    AccountStorageEntry,
    Address,
    GenericResponse,
    ProxyNetworkProvider,
)
from multiversx_sdk.network_providers.config import NetworkProviderConfig
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, Timeout

from mxops.config.config import Config
from mxops.enums import LogGroupEnum, NetworkEnum
from mxops.errors import (
    InvalidConfigValue,
    MaxIterationError,
    StorageIterationError,
)
from mxops.utils.logger import get_logger
from mxops.utils.progress import ProgressLogger


def should_generate_blocks() -> bool:
    """
    Tell whether MxOps should manually drive block production.

    True only on the chain simulator when AUTO_GENERATE_BLOCKS is enabled
    (the default). False on every other network, and on the chain simulator
    when AUTO_GENERATE_BLOCKS is disabled (the simulator auto-produces blocks
    on its own and MxOps should behave like on any other network).

    This helper lives here (rather than in ``config``) only to avoid an import
    cycle: ``config`` is imported by nearly everything, while every call site
    of this helper already imports from ``providers``.

    :return: whether MxOps should generate blocks itself
    :rtype: bool
    """
    config = Config.get_config()
    if config.get_network() != NetworkEnum.CHAIN_SIMULATOR:
        return False
    try:
        raw = config.get("AUTO_GENERATE_BLOCKS")
    except (NoOptionError, NoSectionError):
        return True
    return _parse_bool_option("AUTO_GENERATE_BLOCKS", raw)


def is_set_state_no_generate_enabled() -> bool:
    """
    Tell whether batched set-state pushes should skip block generation on all
    but their last request (SET_STATE_NO_GENERATE, off when missing).

    :return: whether intermediate set-state requests pass noGenerate=true
    :rtype: bool
    """
    try:
        raw = Config.get_config().get("SET_STATE_NO_GENERATE")
    except (NoOptionError, NoSectionError):
        return False
    return _parse_bool_option("SET_STATE_NO_GENERATE", raw)


def _parse_bool_option(option: str, raw: str) -> bool:
    """
    Parse a boolean-like config value.

    :param option: name of the option, for the error message
    :param raw: raw value read from the config
    :return: parsed value
    :raises InvalidConfigValue: if the value is not boolean-like
    """
    normalized = raw.strip().lower()
    if normalized in ("true", "1", "yes", "on"):
        return True
    if normalized in ("false", "0", "no", "off", ""):
        return False
    raise InvalidConfigValue(
        f"Invalid {option} value: {raw!r}. "
        "Expected a boolean-like value (e.g. true/false)."
    )


def _send_set_state(
    proxy: ProxyNetworkProvider,
    states: list[dict],
    overwrite: bool,
    no_generate: bool,
) -> None:
    """
    Send one set-state request.

    :param proxy: proxy network provider with set_state/set_state_overwrite methods
    :param states: account states to push
    :param overwrite: if True, use set_state_overwrite
    :param no_generate: if True, ask the simulator not to generate a block
    """
    send = proxy.set_state_overwrite if overwrite else proxy.set_state
    if no_generate:
        send(states, no_generate=True)
    else:
        send(states)


def set_state_with_batching(
    proxy: ProxyNetworkProvider,
    account_state: dict,
    overwrite: bool = True,
    batch_size: int | None = None,
    min_batch_size: int = 50,
    request_delay: float | None = None,
    generate_final_block: bool = True,
) -> None:
    """
    Set account state with batched storage pairs to avoid timeouts.
    If the account has many storage pairs, they are split into batches.
    On timeout, batch size is reduced and the request is retried.

    The first request sets account metadata (nonce, balance, code, etc.) along
    with the first batch of pairs. Subsequent requests only set additional
    pairs batches using the same address.

    When SET_STATE_NO_GENERATE is enabled, every request but the last passes
    noGenerate=true: the simulator commits each request's state without
    generating a block, and the last request generates the one block that
    makes the whole account visible.

    Note: Unlike get_account_storage_with_fallback which can fall back to a
    standard endpoint, this function raises an error if all retries are
    exhausted, since there is no alternative way to set state.

    :param proxy: proxy network provider with set_state/set_state_overwrite methods
    :param account_state: account state dict containing address, balance,
        nonce, code, pairs, etc.
    :param overwrite: if True, use set_state_overwrite; otherwise use set_state
    :param batch_size: number of pairs per request (default: SET_STATE_BATCH_SIZE)
    :param min_batch_size: minimum batch size before giving up (must be >= 1)
    :param request_delay: delay between requests in seconds (default: 1/API_RATE_LIMIT)
    :param generate_final_block: if False and SET_STATE_NO_GENERATE is enabled,
        the last request skips block generation too (a later request of the
        caller generates the block)
    :raises ValueError: if account_state missing address or min_batch_size < 1
    :raises RuntimeError: if setting state fails after all retries
    """
    logger = get_logger(LogGroupEnum.GNL)

    # Validate inputs
    if min_batch_size < 1:
        raise ValueError("min_batch_size must be at least 1")

    if "address" not in account_state:
        raise ValueError("account_state must contain 'address' key")

    if batch_size is None:
        batch_size = int(Config.get_config().get("SET_STATE_BATCH_SIZE"))

    if request_delay is None:
        request_delay = 1.0 / float(Config.get_config().get("API_RATE_LIMIT"))

    skip_blocks = is_set_state_no_generate_enabled()
    pairs = account_state.get("pairs", {})
    address = account_state["address"]

    # If no pairs or few pairs, just send as-is
    if len(pairs) <= batch_size:
        _send_set_state(
            proxy,
            [account_state],
            overwrite,
            no_generate=skip_blocks and not generate_final_block,
        )
        return

    # Split pairs into batches
    # Note: Python 3.7+ guarantees dict insertion order, so list() is deterministic
    # for a given input dict
    pairs_list = list(pairs.items())
    current_batch_size = batch_size
    original_batch_size = batch_size
    failure_avg_bytes_ref: float | None = None
    pairs_sent = 0
    batches_sent = 0
    is_first_request = True

    while pairs_sent < len(pairs_list):
        # Build batch of pairs
        batch_end = min(pairs_sent + current_batch_size, len(pairs_list))
        batch_pairs = dict(pairs_list[pairs_sent:batch_end])

        # Build state for this request
        if is_first_request:
            # First request includes all account metadata
            state_to_send = {**account_state, "pairs": batch_pairs}
        else:
            # Subsequent requests only include address and pairs
            state_to_send = {"address": address, "pairs": batch_pairs}

        # Try to send with retry logic
        while current_batch_size >= min_batch_size:
            try:
                is_last_request = batch_end == len(pairs_list)
                _send_set_state(
                    proxy,
                    [state_to_send],
                    is_first_request and overwrite,
                    no_generate=skip_blocks
                    and not (generate_final_block and is_last_request),
                )

                # Success - move to next batch
                pairs_sent = batch_end
                is_first_request = False
                batches_sent += 1
                break

            except Exception as e:
                if _is_retryable_error(e):
                    if batch_pairs:
                        failed_total = sum(
                            len(k) + len(v) for k, v in batch_pairs.items()
                        )
                        failure_avg_bytes_ref = failed_total / len(batch_pairs)
                    new_batch_size = current_batch_size // 2
                    logger.info(
                        f"Set state for {address} failed with batch size "
                        f"{current_batch_size}, reducing to {new_batch_size}: {e}"
                    )
                    current_batch_size = new_batch_size

                    if current_batch_size >= min_batch_size:
                        # Rebuild batch with smaller size
                        batch_end = min(
                            pairs_sent + current_batch_size, len(pairs_list)
                        )
                        batch_pairs = dict(pairs_list[pairs_sent:batch_end])
                        if is_first_request:
                            state_to_send = {**account_state, "pairs": batch_pairs}
                        else:
                            state_to_send = {"address": address, "pairs": batch_pairs}

                        if request_delay > 0:
                            sleep(request_delay)
                else:
                    raise
        else:
            # Exhausted min batch size
            raise RuntimeError(
                f"Failed to set state for {address}: batch size reduced below "
                f"minimum ({min_batch_size}) after repeated timeouts. "
                f"Sent {pairs_sent}/{len(pairs_list)} pairs successfully. "
                f"The chain simulator may be in a partial state. "
                f"Consider retrying or increasing min_batch_size."
            )

        # Dynamic batch increase after successful push
        if (
            batch_pairs
            and failure_avg_bytes_ref is not None
            and current_batch_size < original_batch_size
        ):
            total_bytes = sum(len(k) + len(v) for k, v in batch_pairs.items())
            current_avg = total_bytes / len(batch_pairs)
            if current_avg < failure_avg_bytes_ref:
                old_batch_size = current_batch_size
                current_batch_size = min(current_batch_size * 2, original_batch_size)
                logger.info(
                    f"Set state for {address}: avg bytes/pair "
                    f"({current_avg:.0f}) < failure reference "
                    f"({failure_avg_bytes_ref:.0f}), increasing "
                    f"batch size from {old_batch_size} to "
                    f"{current_batch_size}"
                )

        # Delay between successful batches
        if pairs_sent < len(pairs_list) and request_delay > 0:
            sleep(request_delay)

    logger.debug(
        f"Set state for {address} completed: {len(pairs_list)} pairs "
        f"in {batches_sent} batches"
    )


def _is_retryable_error(error: Exception) -> bool:
    """
    Check if an error is retryable (timeout or connection related).

    :param error: exception to check
    :return: True if the error is retryable
    """
    if isinstance(error, (Timeout, RequestsConnectionError)):
        return True
    if isinstance(error, HTTPError):
        # Retry on server errors (502, 503, 504)
        if error.response is not None:
            return error.response.status_code in (502, 503, 504)
    return False


def get_account_storage_with_fallback(
    proxy: ProxyNetworkProvider,
    address: Address,
    num_keys: int | None = None,
    request_delay: float | None = None,
    max_iterations: int = 100000,
    min_batch_size: int = 50,  # Reasonable minimum that balances retries vs giving up
    progress_logger: logging.Logger | None = None,
) -> AccountStorage:
    """
    Fetch all account storage with automatic fallback.
    First tries the paginated /address/iterate-keys endpoint, then falls back
    to the standard /address/{address}/keys endpoint if iteration is not available.

    When a request fails due to timeout or connection errors, the batch size is
    automatically reduced by half and the request is retried, preserving the
    current iterator state. The reduced batch size persists for subsequent
    iterations as large storage values may continue causing issues. If the batch
    size drops below min_batch_size, the function falls back to the standard
    endpoint.

    Note: Empty storage on the first request is treated as the endpoint not being
    enabled, triggering the fallback to the standard endpoint.

    :param proxy: proxy network provider to use
    :param address: address to fetch storage for
    :param num_keys: number of keys per request for iteration (default from config)
    :param request_delay: delay between requests in seconds (default: 1/API_RATE_LIMIT)
    :param max_iterations: maximum iterations to prevent infinite loops
    :param min_batch_size: minimum batch size before falling back to standard endpoint
    :param progress_logger: optional logger for progress reporting on slow operations
    :return: AccountStorage with all entries
    """
    logger = get_logger(LogGroupEnum.GNL)

    if num_keys is None:
        num_keys = int(Config.get_config().get("STORAGE_ITERATION_BATCH_SIZE"))

    if request_delay is None:
        request_delay = 1.0 / float(Config.get_config().get("API_RATE_LIMIT"))

    # Setup progress logger if progress_logger provided
    progress: ProgressLogger | None = None
    if progress_logger is not None:
        # Truncate to first 20 chars of bech32 address for readable logs
        label = address.to_bech32()[:20] + "..."
        progress = ProgressLogger(progress_logger, f"Storage key fetching for {label}")
        progress.start()

    # Try paginated endpoint first
    all_pairs: dict[str, str] = {}
    iterator_state: list[list[int]] = []
    iteration_succeeded = False
    current_batch_size = num_keys
    original_batch_size = num_keys
    last_successful_avg_bytes: float | None = None
    failure_avg_bytes_ref: float | None = None
    bech32_address = address.to_bech32()

    try:
        for iteration in range(max_iterations):
            if iteration > 0 and request_delay > 0:
                sleep(request_delay)

            # Inner retry loop with batch size reduction
            while current_batch_size >= min_batch_size:
                try:
                    url = "address/iterate-keys"
                    data = {
                        "address": bech32_address,
                        "numKeys": current_batch_size,
                        "iteratorState": iterator_state,
                    }
                    response = proxy.do_post_generic(url, data).to_dictionary()
                    pairs = response.get("pairs", {})
                    new_state = response.get("newIteratorState", [])

                    # Check if endpoint is not enabled (empty on first request)
                    if iteration == 0 and not pairs and not new_state:
                        raise StorageIterationError(
                            bech32_address,
                            "endpoint returned empty results "
                            "(feature may not be enabled)",
                        )

                    all_pairs.update(pairs)

                    # Report progress after each batch
                    if progress is not None:
                        progress.update(len(all_pairs))

                    if not new_state:  # Iteration complete
                        iteration_succeeded = True

                    iterator_state = new_state
                    break  # Success - exit inner retry loop

                except StorageIterationError:
                    raise  # Don't retry on this error

                except Exception as e:
                    if _is_retryable_error(e):
                        failure_avg_bytes_ref = last_successful_avg_bytes
                        new_batch_size = current_batch_size // 2
                        logger.info(
                            f"Storage iteration for {bech32_address} failed with "
                            f"batch size {current_batch_size}, reducing to "
                            f"{new_batch_size}. Error: {type(e).__name__}: {e}"
                        )
                        current_batch_size = new_batch_size
                        if current_batch_size >= min_batch_size and request_delay > 0:
                            sleep(request_delay)
                    else:
                        raise

            else:
                # Min batch size exceeded - fall back to standard endpoint
                logger.debug(
                    f"Storage iteration for {bech32_address} exhausted minimum "
                    f"batch size ({min_batch_size}), falling back to standard endpoint"
                )
                break

            # Dynamic batch increase after successful fetch
            if pairs:
                total_bytes = sum(len(k) + len(v) for k, v in pairs.items())
                current_avg = total_bytes / len(pairs)
                if (
                    failure_avg_bytes_ref is not None
                    and current_avg < failure_avg_bytes_ref
                    and current_batch_size < original_batch_size
                ):
                    old_batch_size = current_batch_size
                    current_batch_size = min(
                        current_batch_size * 2, original_batch_size
                    )
                    logger.info(
                        f"Storage iteration for {bech32_address}: "
                        f"avg bytes/key ({current_avg:.0f}) < failure "
                        f"reference ({failure_avg_bytes_ref:.0f}), "
                        f"increasing batch size from {old_batch_size} "
                        f"to {current_batch_size}"
                    )
                last_successful_avg_bytes = current_avg

            if iteration_succeeded:
                break

        else:
            raise MaxIterationError()

    except (StorageIterationError, MaxIterationError):
        iteration_succeeded = False

    except (Timeout, RequestsConnectionError, HTTPError):
        # Expected network errors - fallback silently
        iteration_succeeded = False

    except Exception as e:
        logger.warning(
            f"Unexpected error during storage iteration for {bech32_address}: "
            f"{type(e).__name__}: {e}"
        )
        iteration_succeeded = False

    # If iteration succeeded, convert to AccountStorage
    if iteration_succeeded and all_pairs:
        if progress is not None:
            progress.finish(len(all_pairs))
        entries = [
            AccountStorageEntry(
                raw={k: v},
                key=bytes.fromhex(k).decode("utf-8", errors="replace"),
                value=bytes.fromhex(v),
            )
            for k, v in all_pairs.items()
        ]
        return AccountStorage(raw={"pairs": all_pairs}, entries=entries)

    # Fall back to standard endpoint
    if progress is not None:
        progress.finish(len(all_pairs) if all_pairs else 0)
    return proxy.get_account_storage(address)


def _set_state_with_retry(
    proxy: ProxyNetworkProvider,
    states: list[dict],
    overwrite: bool = False,
    max_retries: int = 3,
    base_delay: float = 1.0,
    no_generate: bool = False,
) -> None:
    """
    Call set_state or set_state_overwrite with retry on transient errors.

    :param proxy: proxy network provider
    :param states: list of account state dicts to push
    :param overwrite: if True, use set_state_overwrite
    :param max_retries: maximum number of retry attempts
    :param base_delay: base delay in seconds for exponential backoff
    :param no_generate: if True, ask the simulator not to generate a block
    """
    logger = get_logger(LogGroupEnum.GNL)
    for attempt in range(max_retries + 1):
        try:
            _send_set_state(proxy, states, overwrite, no_generate)
            return
        except Exception as e:
            if _is_retryable_error(e) and attempt < max_retries:
                delay = base_delay * (2**attempt)
                logger.info(
                    f"set_state failed (attempt {attempt + 1}/{max_retries + 1}), "
                    f"retrying in {delay:.1f}s: {e}"
                )
                sleep(delay)
            else:
                raise


def _estimate_account_bytes(account_state: dict) -> int:
    """Estimate the payload size of an account state dict."""
    pairs = account_state.get("pairs", {})
    pairs_bytes = sum(len(k) + len(v) for k, v in pairs.items())
    metadata_bytes = sum(len(str(v)) for k, v in account_state.items() if k != "pairs")
    return pairs_bytes + metadata_bytes


def set_states_batched(
    proxy: ProxyNetworkProvider,
    account_states: list[dict],
    overwrite: bool = True,
    batch_size: int | None = None,
    min_batch_size: int = 50,
    request_delay: float | None = None,
    target_payload_bytes: int = 2_000_000,
) -> None:
    """
    Push multiple account states to the chain simulator, automatically grouping
    small accounts into batched set_state calls and delegating large accounts
    to set_state_with_batching individually.

    When SET_STATE_NO_GENERATE is enabled, only the last request of the whole
    push generates a block.

    :param proxy: proxy network provider
    :param account_states: list of account state dicts
        (each with 'address', 'pairs', etc.)
    :param overwrite: if True, use set_state_overwrite for the first call
    :param batch_size: pairs batch size for large accounts
        (default: SET_STATE_BATCH_SIZE)
    :param min_batch_size: minimum batch size for large accounts
    :param request_delay: delay between requests (default: 1/API_RATE_LIMIT)
    :param target_payload_bytes: target max payload size per set_state call
    """
    logger = get_logger(LogGroupEnum.GNL)

    if request_delay is None:
        request_delay = 1.0 / float(Config.get_config().get("API_RATE_LIMIT"))

    if not account_states:
        return

    skip_blocks = is_set_state_no_generate_enabled()

    # Separate large accounts from small ones
    small_accounts: list[tuple[dict, int]] = []
    large_accounts: list[dict] = []
    small_bytes = 0

    for account_state in account_states:
        estimated_bytes = _estimate_account_bytes(account_state)
        if estimated_bytes > target_payload_bytes:
            large_accounts.append(account_state)
        else:
            small_accounts.append((account_state, estimated_bytes))
            small_bytes += estimated_bytes

    total_accounts = len(account_states)
    accounts_pushed = 0
    batch_count = 0

    progress = ProgressLogger(logger, "State push")
    progress.start()

    # Step 1: Push the first batch (small accounts up to target size)
    # with overwrite if requested, to establish initial state
    first_batch: list[dict] = []
    first_batch_bytes = 0

    remaining_small: list[tuple] = []
    for account_state, est_bytes in small_accounts:
        if first_batch_bytes + est_bytes <= target_payload_bytes or not first_batch:
            first_batch.append(account_state)
            first_batch_bytes += est_bytes
        else:
            remaining_small.append((account_state, est_bytes))

    if first_batch:
        is_last_request = not remaining_small and not large_accounts
        _set_state_with_retry(
            proxy,
            first_batch,
            overwrite=overwrite,
            no_generate=skip_blocks and not is_last_request,
        )
        batch_count += 1
        accounts_pushed += len(first_batch)
        progress.update(accounts_pushed, f"/ {total_accounts}")

    # Step 2: Push remaining small accounts in batches
    current_batch: list[dict] = []
    current_batch_bytes = 0

    for account_state, est_bytes in remaining_small:
        if current_batch_bytes + est_bytes > target_payload_bytes and current_batch:
            _set_state_with_retry(proxy, current_batch, no_generate=skip_blocks)
            batch_count += 1
            accounts_pushed += len(current_batch)
            progress.update(accounts_pushed, f"/ {total_accounts}")
            current_batch = []
            current_batch_bytes = 0
            if request_delay > 0:
                sleep(request_delay)

        current_batch.append(account_state)
        current_batch_bytes += est_bytes

    if current_batch:
        _set_state_with_retry(
            proxy,
            current_batch,
            no_generate=skip_blocks and bool(large_accounts),
        )
        batch_count += 1
        accounts_pushed += len(current_batch)
        progress.update(accounts_pushed, f"/ {total_accounts}")

    # Step 3: Push large accounts sequentially with batched pairs
    if large_accounts:
        logger.info(
            f"Pushing {len(large_accounts)} large accounts with batched storage pairs"
        )
        for index, account_state in enumerate(large_accounts):
            set_state_with_batching(
                proxy,
                account_state,
                overwrite=False,
                batch_size=batch_size,
                min_batch_size=min_batch_size,
                request_delay=request_delay,
                generate_final_block=index == len(large_accounts) - 1,
            )
            accounts_pushed += 1
            progress.update(accounts_pushed, f"/ {total_accounts}")

    progress.finish(accounts_pushed)
    logger.debug(
        f"set_states_batched completed: {total_accounts} accounts "
        f"pushed in {batch_count} batches"
        + (
            f" + {len(large_accounts)} large individual pushes"
            if large_accounts
            else ""
        )
    )


class MyProxyNetworkProvider(ProxyNetworkProvider):
    _instance = None

    def __init__(self):
        super().__init__(self.url, config=self._provider_config)

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(MyProxyNetworkProvider, cls).__new__(cls)
            cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        config = Config.get_config()
        self.url = config.get("PROXY")
        timeout = int(config.get("PROXY_TIMEOUT"))
        self._provider_config = NetworkProviderConfig(
            requests_options={"timeout": timeout}
        )

    def get_initial_wallets(self) -> dict:
        url = "simulator/initial-wallets"
        return self.do_get_generic(url).to_dictionary()

    def generate_blocks_until_tx_completion(self, tx_hash: str) -> GenericResponse:
        url = f"simulator/generate-blocks-until-transaction-processed/{tx_hash}"
        return self.do_post_generic(url, None)

    def generate_blocks(self, n_blocks: int) -> GenericResponse:
        url = f"simulator/generate-blocks/{n_blocks}"
        return self.do_post_generic(url, None)

    def generate_blocks_until_epoch(self, epoch: int) -> GenericResponse:
        url = f"simulator/generate-blocks-until-epoch-reached/{epoch}"
        return self.do_post_generic(url, None)

    def set_state(
        self, states: list[dict], no_generate: bool = False
    ) -> GenericResponse:
        """Set the state of accounts on the chain simulator.

        :param states: account states to set
        :param no_generate: if True, the simulator commits the state without
            generating a block: it becomes visible to the API at the next block
        :return: response from the chain simulator
        """
        url = "simulator/set-state"
        if no_generate:
            url += "?noGenerate=true"
        return self.do_post_generic(url, states)

    def set_address_state(self, address: str, keys: dict[str, str]) -> GenericResponse:
        """Set specific storage key-value pairs for an address on the chain simulator.

        :param address: bech32 address to set state for
        :param keys: hex-encoded key-value pairs to set
        :return: response from the chain simulator
        """
        url = f"simulator/address/{address}/set-state"
        return self.do_post_generic(url, keys)

    def set_state_overwrite(
        self, states: list[dict], no_generate: bool = False
    ) -> GenericResponse:
        """Replace the state of accounts on the chain simulator.

        :param states: account states to set
        :param no_generate: if True, the simulator commits the state without
            generating a block: it becomes visible to the API at the next block
        :return: response from the chain simulator
        """
        url = "simulator/set-state-overwrite"
        if no_generate:
            url += "?noGenerate=true"
        return self.do_post_generic(url, states)

    def iterate_keys(
        self,
        address: Address,
        num_keys: int,
        iterator_state: list[list[int]],
    ) -> tuple[dict[str, str], list[list[int]]]:
        """
        Make a single request to the iterate-keys endpoint.

        :param address: address to fetch storage for
        :param num_keys: number of keys to fetch per request
        :param iterator_state: current iterator state (empty list for first request)
        :return: tuple of (pairs dict, new_iterator_state)
        """
        url = "address/iterate-keys"
        data = {
            "address": address.to_bech32(),
            "numKeys": num_keys,
            "iteratorState": iterator_state,
        }
        response = self.do_post_generic(url, data).to_dictionary()
        pairs = response.get("pairs", {})
        new_state = response.get("newIteratorState", [])
        return pairs, new_state

    def get_account_storage_iter(
        self,
        address: Address,
        num_keys: int | None = None,
        request_delay: float | None = None,
        max_iterations: int = 100000,
    ) -> dict[str, str]:
        """
        Fetch all account storage using the paginated /address/iterate-keys endpoint.
        Handles iterator state automatically and aggregates all results.

        :param address: address to fetch storage for
        :param num_keys: number of keys per request (default from config)
        :param request_delay: delay between requests in seconds
            (default: 1/API_RATE_LIMIT)
        :param max_iterations: maximum iterations to prevent infinite loops
        :return: dict of all storage pairs {hex_key: hex_value}
        :raises StorageIterationError: if endpoint returns empty on first request
        :raises MaxIterationError: if max_iterations is exceeded
        """
        if num_keys is None:
            num_keys = int(Config.get_config().get("STORAGE_ITERATION_BATCH_SIZE"))

        if request_delay is None:
            request_delay = 1.0 / float(Config.get_config().get("API_RATE_LIMIT"))

        all_pairs: dict[str, str] = {}
        iterator_state: list[list[int]] = []

        for iteration in range(max_iterations):
            if iteration > 0 and request_delay > 0:
                sleep(request_delay)

            pairs, new_state = self.iterate_keys(address, num_keys, iterator_state)

            # Check if endpoint is not enabled (empty on first request)
            if iteration == 0 and not pairs and not new_state:
                raise StorageIterationError(
                    address.to_bech32(),
                    "endpoint returned empty results (feature may not be enabled)",
                )

            all_pairs.update(pairs)

            if not new_state:  # Iteration complete
                break

            iterator_state = new_state
        else:
            raise MaxIterationError()

        return all_pairs

    def get_all_account_storage(
        self,
        address: Address,
        num_keys: int | None = None,
        request_delay: float | None = None,
        max_iterations: int = 100000,
    ) -> dict[str, str]:
        """
        Fetch all account storage with automatic fallback.
        First tries the paginated /address/iterate-keys endpoint, then falls back
        to the standard /address/{address}/keys endpoint if iteration is not available.

        :param address: address to fetch storage for
        :param num_keys: number of keys per request for iteration (default from config)
        :param request_delay: delay between requests in seconds
            (default: 1/API_RATE_LIMIT)
        :param max_iterations: maximum iterations to prevent infinite loops
        :return: dict of all storage pairs {hex_key: hex_value}
        """
        # Try paginated endpoint first
        try:
            return self.get_account_storage_iter(
                address, num_keys, request_delay, max_iterations
            )
        except StorageIterationError:
            pass  # Fall back to standard endpoint

        # Fall back to standard endpoint
        storage = self.get_account_storage(address)
        all_pairs: dict[str, str] = {}
        for entry in storage.entries:
            all_pairs.update(entry.raw)
        return all_pairs
