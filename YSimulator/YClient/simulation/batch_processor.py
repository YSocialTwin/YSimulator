"""
Batch Processor Module for YClient Simulation.

This module handles batching and processing of LLM calls in the scatter/gather pattern.
Collects pending LLM futures, resolves them in parallel, and converts to actions.

The scatter/gather pattern:
- Scatter: Fire off all LLM calls immediately without waiting
- Gather: Wait once for all LLM results simultaneously

Extracted from client.py as part of Phase 2 refactoring.
Updated in Phase 3 to use LLM service layer.
"""

import logging
import time
import uuid
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import ray

from YSimulator import protocol_tokens
from YSimulator.YClient import server_reads
from YSimulator.YClient.classes.ray_models import ActionDTO
from YSimulator.YClient.llm_utils import (
    BatchHandler,
    CostTracker,
    LLMManager,
    ResponseParser,
    RetryHandler,
)
from YSimulator.YClient.text_support.cleaning import strip_invalid_mentions
from YSimulator.YClient.text_support.text_annotator import annotate_text

# Constants
REACTION_TYPES = ["LIKE", "LOVE", "LAUGH", "ANGRY", "SAD", "IGNORE"]
REPORT_TYPES = ["REPORT_TOXIC", "REPORT_OFFENSIVE"]

# Token estimation constants (Phase 3: LLM usage tracking)
# Rough estimates for tracking purposes - actual tokens may vary
CHARS_PER_TOKEN = 4  # Approximate: English text averages ~4 chars per token
PROMPT_TOKENS_POST = 100  # Estimated prompt tokens for post generation
PROMPT_TOKENS_COMMENT = 120  # Estimated prompt tokens for comment/reaction generation
PROMPT_TOKENS_FOLLOW = 60  # Estimated prompt tokens for follow decision
REACTION_OUTPUT_TOKENS = 5  # Simple reaction outputs (LIKE, LOVE, etc.)
LLM_BATCH_TIMEOUT_SECONDS = 60.0
LLM_BATCH_TIMEOUT_SECONDS_MAX = 300.0
VLLM_BATCH_MAX_CHUNK_SIZE = 8
# Emotion and opinion requests are short: they travel in larger chunks
VLLM_BATCH_MIN_ANNOTATION_CHUNK_SIZE = 64
VLLM_BATCH_RETRY_ATTEMPTS = 3
VLLM_BATCH_RETRY_INITIAL_DELAY = 1.5
VLLM_BATCH_RETRY_MAX_DELAY = 12.0


class BatchProcessor:
    """
    Processes batches of LLM calls using scatter/gather pattern.

    Handles three types of LLM calls:
    - Posts (content generation)
    - Reactions (comments, reactions, shares)
    - Follows (follow decisions)

    Now uses LLM service layer (Phase 3) for improved error handling and validation.
    """

    def __init__(
        self,
        server,
        client_id: str,
        llm,
        enable_sentiment: bool,
        enable_toxicity: bool,
        enable_emotions: bool,
        perspective_api_key: Optional[str],
        logger: logging.Logger,
        cost_tracker: Optional[CostTracker] = None,
        batch_chunk_size: Optional[int] = None,
    ):
        """
        Initialize the BatchProcessor.

        Args:
            server: Ray server actor handle
            client_id: Client identifier
            llm: LLM handle for text annotation
            enable_sentiment: Whether sentiment analysis is enabled
            enable_toxicity: Whether toxicity detection is enabled
            enable_emotions: Whether emotion detection is enabled
            perspective_api_key: API key for Perspective API
            logger: Logger instance
            cost_tracker: Optional CostTracker for monitoring LLM usage
            batch_chunk_size: Requests per batch call (``llm.batch_chunk_size``, default 8)
        """
        self.server = server
        self.client_id = client_id
        self.llm = llm  # Keep raw LLM handle for text_annotator compatibility
        self.enable_sentiment = enable_sentiment
        self.enable_toxicity = enable_toxicity
        self.enable_emotions = enable_emotions
        self.perspective_api_key = perspective_api_key
        self.logger = logger

        # Phase 3: Initialize all LLM utilities modules
        self.llm_manager = LLMManager(llm, logger=logger)  # Wrap LLM for consistent interface
        self.batch_handler = BatchHandler(logger=logger)
        self.retry_handler = RetryHandler(
            max_retries=3, initial_delay=1.0, logger=logger
        )  # Add retry logic
        self.response_parser = ResponseParser(logger=logger)
        self.cost_tracker = cost_tracker  # Optional cost tracking
        try:
            self.batch_chunk_size = max(1, int(batch_chunk_size or VLLM_BATCH_MAX_CHUNK_SIZE))
        except (TypeError, ValueError):
            logger.warning(f"Invalid llm.batch_chunk_size: {batch_chunk_size!r}; using the default")
            self.batch_chunk_size = VLLM_BATCH_MAX_CHUNK_SIZE
        # Pool position that the next batch call has to use (None: route by agent)
        self._actor_slot: Optional[int] = None
        self._username_validity_cache = {}

    def _get_llm_actor(self, agent_id: Optional[str] = None):
        """
        Get LLM actor handle, following YClient patterns.

        Handles both single actor and load balancer cases safely.
        Follows the pattern from llm_manager._get_llm_actor_for_manager.

        Args:
            agent_id: Optional agent ID for load balancing

        Returns:
            LLM actor handle
        """
        # Check class name to avoid issues with Mock objects (YClient pattern)
        if self.llm.__class__.__name__ in ("LLMLoadBalancer", "LLMActorPool"):
            if getattr(self, "_actor_slot", None) is not None:
                return self.llm.get_live_actor_at(self._actor_slot)
            if hasattr(self.llm, "get_live_actor_for_agent"):
                if agent_id is None:
                    return self.llm.get_live_actor_for_agent("batch")
                return self.llm.get_live_actor_for_agent(agent_id)
            if agent_id is None:
                # Fallback to first actor if no agent_id provided
                return self.llm.get_all_actors()[0]
            return self.llm.get_actor_for_agent(agent_id)
        # Direct actor handle (including Ray actors)
        return self.llm

    def _is_valid_username(self, username: str) -> bool:
        """Check username validity through the server and cache the result."""
        if not username:
            return False
        cache_key = username.lower()
        if cache_key in self._username_validity_cache:
            return self._username_validity_cache[cache_key]
        try:
            user = ray.get(
                self.server.get_user_by_username.remote(username, client_id=self.client_id)
            )
            is_valid = bool(user)
        except Exception as exc:
            self.logger.warning(f"Username validation failed for @{username}: {exc}")
            is_valid = False
        self._username_validity_cache[cache_key] = is_valid
        return is_valid

    def _strip_invalid_mentions(self, text: str) -> str:
        """Remove mentions that do not resolve to a real user."""
        return strip_invalid_mentions(text, self._is_valid_username)

    def _resolve_vllm_batch_timeout(self, batch_size: int) -> float:
        """Scale the wait budget with batch size while keeping a hard upper bound."""
        if batch_size <= 0:
            return LLM_BATCH_TIMEOUT_SECONDS
        return min(
            LLM_BATCH_TIMEOUT_SECONDS_MAX,
            max(LLM_BATCH_TIMEOUT_SECONDS, float(batch_size) * 8.0),
        )

    @staticmethod
    def _chunk_requests(
        requests: List[Dict[str, Any]], max_chunk_size: int
    ) -> List[List[Dict[str, Any]]]:
        """Split requests into smaller chunks to avoid oversized vLLM batches."""
        if max_chunk_size <= 0 or len(requests) <= max_chunk_size:
            return [requests]
        return [requests[i : i + max_chunk_size] for i in range(0, len(requests), max_chunk_size)]

    def _resolve_batch_future(
        self,
        batch_future,
        error_message: str,
        timeout_seconds: float = LLM_BATCH_TIMEOUT_SECONDS,
    ):
        """Resolve a batched Ray future with a bounded wait and no noisy retries."""
        deadline = time.monotonic() + float(timeout_seconds)
        poll_interval = min(5.0, max(1.0, float(timeout_seconds) / 10.0))

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{error_message} timed out after {timeout_seconds:.0f}s")

            ready, _ = ray.wait(
                [batch_future],
                num_returns=1,
                timeout=min(poll_interval, remaining),
            )
            if ready:
                return ray.get(ready[0])

    def _actor_count(self) -> int:
        """Number of LLM actors that can work at the same time."""
        if self.llm.__class__.__name__ in ("LLMLoadBalancer", "LLMActorPool"):
            count = getattr(self.llm, "num_actors", None)
            if count is None:
                count = len(self.llm.get_all_actors())
            return max(1, int(count))
        return 1

    def _submit_to_slot(self, slot: int, call: Callable[[], Any]) -> Any:
        """Run a batch call against the actor at position ``slot`` of the pool."""
        self._actor_slot = slot
        try:
            return call()
        finally:
            self._actor_slot = None

    def _resolve_vllm_request_batches(
        self,
        batch_requests: List[Dict[str, Any]],
        batch_call_fn: Callable[[List[Dict[str, Any]]], Any],
        single_call_fn: Optional[Callable[[Dict[str, Any]], Any]],
        error_message: str,
        timeout_seconds: float,
        max_chunk_size: Optional[int] = None,
        fallback: Optional[Callable[[], Any]] = None,
    ) -> List[Any]:
        """
        Resolve batch requests in bounded chunks with retry and backoff.

        With a pool of actors the list is divided among them and one chunk per actor is sent before
        the first is awaited; with a single actor the chunks go one after the other. Results keep the
        order of the requests. A chunk that keeps failing raises, unless ``fallback`` gives the value
        to use for each of its requests.
        """
        if not batch_requests:
            return []

        actors = self._actor_count()
        chunk_size = max_chunk_size or getattr(self, "batch_chunk_size", VLLM_BATCH_MAX_CHUNK_SIZE)
        if actors > 1:
            chunk_size = min(chunk_size, -(-len(batch_requests) // actors))
        chunks = self._chunk_requests(batch_requests, chunk_size)

        results: List[Any] = []
        total_chunks = len(chunks)
        in_flight: Dict[int, Any] = {}
        for index, chunk in enumerate(chunks):
            # One chunk per actor is in flight
            if actors > 1 and index % actors == 0:
                for ahead in range(index, min(index + actors, total_chunks)):
                    try:
                        in_flight[ahead] = self._submit_to_slot(
                            ahead % actors, lambda c=chunks[ahead]: batch_call_fn(c)
                        )
                    except Exception as exc:
                        self.logger.warning(f"{error_message}: could not send a chunk: {exc}")
            try:
                results.extend(
                    self._resolve_chunk(
                        chunk,
                        index + 1,
                        total_chunks,
                        batch_call_fn,
                        single_call_fn,
                        error_message,
                        slot=index % actors if actors > 1 else None,
                        pending=in_flight.pop(index, None),
                    )
                )
            except Exception:
                if fallback is None:
                    raise
                results.extend(fallback() for _ in chunk)

        return results

    def _resolve_chunk(
        self,
        chunk: List[Dict[str, Any]],
        chunk_index: int,
        total_chunks: int,
        batch_call_fn: Callable[[List[Dict[str, Any]]], Any],
        single_call_fn: Optional[Callable[[Dict[str, Any]], Any]],
        error_message: str,
        slot: Optional[int] = None,
        pending: Any = None,
    ) -> List[Any]:
        """One chunk, retried with backoff; ``pending`` is its already submitted first attempt."""
        chunk_timeout = self._resolve_vllm_batch_timeout(len(chunk))
        delay = VLLM_BATCH_RETRY_INITIAL_DELAY

        def send(call):
            return call() if slot is None else self._submit_to_slot(slot, call)

        for attempt in range(1, VLLM_BATCH_RETRY_ATTEMPTS + 1):
            try:
                self.logger.info(
                    f"{error_message}: processing chunk {chunk_index}/{total_chunks} "
                    f"with {len(chunk)} request(s), attempt {attempt}/{VLLM_BATCH_RETRY_ATTEMPTS}, "
                    f"timeout={chunk_timeout:.0f}s"
                )
                if pending is not None:
                    batch_future, pending = pending, None
                else:
                    batch_future = send(lambda: batch_call_fn(chunk))
                chunk_results = self._resolve_batch_future(
                    batch_future, error_message, timeout_seconds=chunk_timeout
                )
                if not isinstance(chunk_results, list):
                    chunk_results = [chunk_results]
                return chunk_results
            except Exception as exc:
                if len(chunk) == 1 and single_call_fn is not None:
                    self.logger.warning(
                        f"{error_message} failed for a single request: {exc}. "
                        "Retrying with the direct single-request path."
                    )
                    single_result = self._resolve_batch_future(
                        send(lambda: single_call_fn(chunk[0])),
                        f"{error_message} single-request fallback",
                        timeout_seconds=LLM_BATCH_TIMEOUT_SECONDS_MAX,
                    )
                    return single_result if isinstance(single_result, list) else [single_result]

                if attempt < VLLM_BATCH_RETRY_ATTEMPTS:
                    self.logger.warning(
                        f"{error_message} failed for chunk {chunk_index}/{total_chunks} "
                        f"on attempt {attempt}: {exc}. Retrying in {delay:.1f}s"
                    )
                    time.sleep(delay)
                    delay = min(delay * 2.0, VLLM_BATCH_RETRY_MAX_DELAY)
                    continue

                self.logger.error(
                    f"{error_message} failed for chunk {chunk_index}/{total_chunks} "
                    f"after {VLLM_BATCH_RETRY_ATTEMPTS} attempts: {exc}"
                )
                raise

    def _annotation_chunk_size(self) -> int:
        return max(
            VLLM_BATCH_MIN_ANNOTATION_CHUNK_SIZE,
            getattr(self, "batch_chunk_size", VLLM_BATCH_MAX_CHUNK_SIZE),
        )

    def _batch_emotions(self, texts: List[str], error_message: str) -> List[Any]:
        """Emotions of several texts; a failing chunk leaves only its own texts without them."""
        return self._resolve_vllm_request_batches(
            batch_requests=texts,
            batch_call_fn=lambda chunk: self._get_llm_actor().extract_emotions_batch.remote(chunk),
            single_call_fn=None,
            error_message=error_message,
            timeout_seconds=LLM_BATCH_TIMEOUT_SECONDS,
            max_chunk_size=self._annotation_chunk_size(),
            fallback=list,
        )

    def _is_vllm_backend(self) -> bool:
        """
        Check if the LLM backend is vLLM by checking for generate_post_batch method.

        Follows YClient pattern of checking class capabilities safely.

        Returns:
            bool: True if using vLLM backend, False otherwise (Ollama)
        """
        try:
            # Get an LLM actor to check its capabilities (using YClient pattern)
            test_actor = self._get_llm_actor()

            # Check if the actor has generate_post_batch method
            # Use hasattr on the actor class to avoid remote calls
            return hasattr(test_actor, "generate_post_batch")
        except Exception as e:
            self.logger.debug(f"Could not determine LLM backend type: {e}, defaulting to Ollama")
            return False

    def gather_pending_llm_posts(
        self,
        pending_llm_posts: List[Tuple],
        actions: List[ActionDTO],
        day: Optional[int] = None,
        slot: Optional[int] = None,
    ) -> None:
        """
        Gather and resolve all pending LLM post generation calls.

        When vLLM backend is detected, uses batch inference for improved performance.
        Otherwise, falls back to standard scatter/gather pattern (Ollama).

        Args:
            pending_llm_posts: List of tuples:
                - (agent_id, cluster_id, future, topic_or_article_id) for regular/news posts
                - (agent_id, cluster_id, future, None, image_id, topic_ids) for image posts
            actions: List to append resolved post actions to
            day: Current simulation day (optional, needed for vLLM batching)
            slot: Current time slot (optional, needed for vLLM batching)
        """
        if not pending_llm_posts:
            return

        # Check if using vLLM backend for batch inference
        use_vllm_batching = self._is_vllm_backend()

        if use_vllm_batching:
            self.logger.info(f"Using vLLM batch inference for {len(pending_llm_posts)} posts")
            self._gather_posts_with_vllm_batch(pending_llm_posts, actions, day, slot)
        else:
            self.logger.debug(
                f"Using standard scatter/gather for {len(pending_llm_posts)} posts (Ollama)"
            )
            self._gather_posts_standard(pending_llm_posts, actions)

    def _gather_posts_standard(
        self, pending_llm_posts: List[Tuple], actions: List[ActionDTO]
    ) -> None:
        """
        Standard scatter/gather pattern for Ollama backend (default).

        Args:
            pending_llm_posts: List of pending post tuples (supports both old and new formats)
            actions: List to append resolved post actions to
        """
        # Phase 3: Use batch_handler with retry logic for robustness
        # Filter out None futures (used for vLLM batching placeholders)
        futures = [p[2] for p in pending_llm_posts if p[2] is not None]

        if not futures:
            # All futures are None - shouldn't happen in standard path
            self.logger.warning("No valid futures in standard gather, skipping")
            return

        results = self.retry_handler.retry_with_backoff(
            self.batch_handler.gather_futures, futures, error_message="Gathering LLM post futures"
        )  # Blocks once for ALL posts with automatic retries

        # Create mapping from non-None futures back to pending items
        future_to_index = {}
        result_index = 0
        for i, pending_item in enumerate(pending_llm_posts):
            if pending_item[2] is not None:
                future_to_index[result_index] = i
                result_index += 1

        for result_idx, res_txt in enumerate(results):
            pending_idx = future_to_index[result_idx]
            pending_item = pending_llm_posts[pending_idx]
            a_id = pending_item[0]
            cid = pending_item[1]

            # Phase 3: Validate response
            res_txt = self.response_parser.parse_text_response(res_txt, default="")
            if not res_txt or not res_txt.strip():
                self.logger.warning(
                    f"Empty or whitespace-only LLM post response for agent {a_id}, skipping"
                )
                continue

            # Phase 3: Track LLM usage (estimate tokens from content length)
            if self.cost_tracker:
                output_tokens = len(res_txt) // CHARS_PER_TOKEN
                self.cost_tracker.record_call("generate_post", PROMPT_TOKENS_POST, output_tokens)

            res_txt = self._strip_invalid_mentions(res_txt)
            # Check if this is an image post (has 8 elements with image_id at position 7)
            if len(pending_item) == 8:
                # Image post: (agent_id, cluster_id, future, None, day, slot, agent_attrs, image_id)
                agent_id, cluster_id, future, _, day_val, slot_val, agent_attrs, image_id = (
                    pending_item
                )
                action = ActionDTO(a_id, cid, "POST", content=res_txt)
                action.image_id = image_id  # Set image_id as attribute
                self.logger.info(
                    f"LLM image post for agent {a_id}: image_id={image_id}, "
                    f"has_image_id_attr={hasattr(action, 'image_id')}, content_len={len(res_txt)}"
                )
            elif len(pending_item) == 6:
                # Old image post format: (agent_id, cluster_id, future, None, image_id, topic_ids)
                # Keep for backward compatibility
                _, _, _, _, image_id, topic_ids = pending_item
                action = ActionDTO(a_id, cid, "POST", content=res_txt)
                action.image_id = image_id  # Set image_id as attribute
                action.topic_ids = topic_ids  # Store for later processing
                self.logger.info(
                    f"LLM image post (old format) for agent {a_id}: image_id={image_id}, "
                    f"has_image_id_attr={hasattr(action, 'image_id')}, topics={len(topic_ids)}, content_len={len(res_txt)}"
                )
            else:
                # Regular/news post: Old format (agent_id, cluster_id, future, topic_or_article_id)
                # Or new format: (agent_id, cluster_id, future, topic, day, slot, agent_attrs)
                # Extract topic from position 3 in both cases
                topic_or_article = pending_item[3] if len(pending_item) > 3 else None
                action = ActionDTO(a_id, cid, "POST", content=res_txt)

                # DEBUG: Log the pending_item structure for page agents
                if topic_or_article:
                    self.logger.debug(
                        f"Agent {a_id} post: pending_item length={len(pending_item)}, "
                        f"position[3]={topic_or_article}, type={type(topic_or_article)}, "
                        f"content preview={res_txt[:50]}..."
                    )

                # Check if the fourth element is an article_id (UUID format) or a topic (string)
                if topic_or_article:
                    # Try to parse as UUID - if successful, it's an article_id
                    try:
                        uuid.UUID(topic_or_article)
                        action.article_id = topic_or_article
                        self.logger.info(
                            f"LLM post for agent {a_id}: ✅ article_id={topic_or_article}, content_len={len(res_txt)}"
                        )
                    except ValueError:
                        # Not a valid UUID, treat as topic string
                        action.topic = topic_or_article
                        self.logger.info(
                            f"LLM post for agent {a_id}: topic={topic_or_article}, content_len={len(res_txt)}"
                        )
                    except Exception as e:
                        # Unexpected error during UUID validation
                        self.logger.error(
                            f"Agent {a_id} post: Error validating UUID for '{topic_or_article}': {e}"
                        )
                        # Still try to set it as article_id if it looks like a UUID
                        if (
                            isinstance(topic_or_article, str)
                            and len(topic_or_article) == 36
                            and topic_or_article.count("-") == 4
                        ):
                            self.logger.warning(
                                f"Agent {a_id}: Setting article_id despite UUID validation error"
                            )
                            action.article_id = topic_or_article
                else:
                    # Log when there's NO article_id/topic but content mentions article
                    if "check out this article" in res_txt.lower():
                        self.logger.warning(
                            f"Agent {a_id}: Post mentions article but NO article_id/topic in pending_item! "
                            f"Content: {res_txt[:100]}..."
                        )
                    else:
                        self.logger.info(
                            f"LLM post for agent {a_id}: NO article_id/topic, content_len={len(res_txt)}"
                        )

            # Annotate the post text
            annotations = annotate_text(
                res_txt,
                enable_sentiment=self.enable_sentiment,
                enable_toxicity=self.enable_toxicity,
                perspective_api_key=self.perspective_api_key,
                enable_emotions=self.enable_emotions,
                llm_handle=self.llm,
                defer_emotions=True,
            )
            action.annotations = annotations
            self.logger.info(
                f"LLM post annotated for agent {a_id}: has_sentiment={bool( annotations.get('sentiment'))}, has_toxicity={bool( annotations.get('toxicity'))}, has_emotions={bool( annotations.get('emotions'))}, hashtags={len( annotations.get( 'hashtags', []))}, mentions={len( annotations.get( 'mentions', []))}"
            )

            actions.append(action)

        self._resolve_deferred_emotions(actions)

    def _gather_posts_with_vllm_batch(
        self,
        pending_llm_posts: List[Tuple],
        actions: List[ActionDTO],
        day: Optional[int] = None,
        slot: Optional[int] = None,
    ) -> None:
        """
        vLLM batch inference pattern for improved performance.

        Collects all post generation requests and processes them in a single batch
        call to vLLM's generate_post_batch method, which is significantly faster
        than individual calls.

        Args:
            pending_llm_posts: List of pending post tuples
            actions: List to append resolved post actions to
            day: Current simulation day (fallback if not in tuple)
            slot: Current time slot (fallback if not in tuple)
        """
        # Separate posts into batchable (with agent_attrs) and non-batchable
        batchable_posts = []
        non_batchable_posts = []

        for pending_item in pending_llm_posts:
            # New format: (agent_id, cluster_id, future, topic, day, slot, agent_attrs)
            # Old format: (agent_id, cluster_id, future, topic) or image posts with 6 elements
            if len(pending_item) >= 7:
                # Has all info needed for batching
                batchable_posts.append(pending_item)
            else:
                # Missing agent_attrs or other info, fall back to standard gather for these
                non_batchable_posts.append(pending_item)

        # Process batchable posts with vLLM batch inference
        if batchable_posts:
            self.logger.info(f"Processing {len(batchable_posts)} posts with vLLM batch inference")
            self._process_vllm_batch(batchable_posts, actions)

        # Process non-batchable posts with standard gather
        if non_batchable_posts:
            self.logger.info(
                f"Processing {len(non_batchable_posts)} posts with standard gather (missing metadata)"
            )
            self._gather_posts_standard(non_batchable_posts, actions)

    def _process_vllm_batch(self, batchable_posts: List[Tuple], actions: List[ActionDTO]) -> None:
        """
        Process posts using vLLM's generate_post_batch method.

        Args:
            batchable_posts: List of tuples with format (agent_id, cluster_id, future, topic, day, slot, agent_attrs)
            actions: List to append resolved post actions to
        """

        def unpack_post_item(item: Tuple):
            if len(item) < 7:
                raise ValueError(
                    f"Expected at least 7 fields in vLLM post item, got {len(item)}: {item!r}"
                )
            agent_id, cluster_id, future, topic, item_day, item_slot, agent_attrs, *extra = item
            image_id = extra[0] if extra else None
            return agent_id, cluster_id, future, topic, item_day, item_slot, agent_attrs, image_id

        # Build batch requests
        batch_requests = []
        for item in batchable_posts:
            (
                agent_id,
                cluster_id,
                future,
                topic,
                item_day,
                item_slot,
                agent_attrs,
                _image_id,
            ) = unpack_post_item(item)

            # Check if article content is already in agent_attrs (optimization to avoid DB fetch)
            article_content = None
            if agent_attrs and "article" in agent_attrs:
                # Article content was passed directly through agent_attrs
                article_content = agent_attrs["article"]
                self.logger.info(
                    f"✅ Using article from agent_attrs (no DB fetch needed): '{article_content.get('title', '')[:50]}...'"
                )
            elif topic:
                # Fallback: Fetch article from DB if not in agent_attrs
                self.logger.debug(f"Processing batch post with topic: {topic}, type: {type(topic)}")
                try:
                    uuid.UUID(topic)  # Validate it's a UUID
                    # This is an article_id - fetch article for news commentary
                    self.logger.info(f"Topic {topic} is UUID - fetching article from DB (fallback)")
                    article_data = ray.get(
                        self.server.get_article.remote(topic, client_id=self.client_id)
                    )

                    if article_data:
                        self.logger.info(
                            f"✅ Article fetched from DB: {article_data.get('title', 'NO TITLE')[:100]}"
                        )
                        article_content = {
                            "id": topic,
                            "title": article_data.get("title", ""),
                            "summary": article_data.get(
                                "summary", article_data.get("description", "")
                            ),
                        }
                        self.logger.info(
                            f"✅ Article content prepared for batch: title='{article_content['title'][:50]}...', summary_len={len(article_content['summary'])}"
                        )
                    else:
                        self.logger.warning(
                            f"❌ Article fetch returned None for article_id {topic}"
                        )
                except ValueError:
                    # Not a UUID - regular topic
                    self.logger.debug(f"Topic {topic} is not UUID - treating as regular topic")
                except Exception as e:
                    # Fetch failed
                    self.logger.error(
                        f"❌ Failed to fetch article {topic}: {type(e).__name__}: {e}"
                    )
            else:
                self.logger.debug(f"No topic or article in agent_attrs")

            if article_content:
                self.logger.info(
                    f"✅ Adding batch request WITH article: {article_content.get('title', '')[:30]}..."
                )
            else:
                self.logger.debug(f"Adding batch request WITHOUT article (regular post)")

            batch_requests.append(
                {
                    "agent_id": agent_id,
                    "cluster_id": cluster_id,
                    "day": item_day,
                    "slot": item_slot,
                    "agent_attrs": agent_attrs,
                    "article": article_content,  # Include article for news posts
                }
            )

        # Call generate_post_batch with retry logic
        self.logger.info(f"Calling generate_post_batch for {len(batch_requests)} requests")
        results = self._resolve_vllm_request_batches(
            batch_requests=batch_requests,
            batch_call_fn=lambda requests: self._get_llm_actor(
                requests[0].get("agent_id")
            ).generate_post_batch.remote(requests),
            single_call_fn=lambda request: self._get_llm_actor(
                request.get("agent_id")
            ).generate_post.remote(
                request["cluster_id"],
                request["day"],
                request["slot"],
                request.get("agent_attrs"),
            ),
            error_message="vLLM batch post generation",
            timeout_seconds=self._resolve_vllm_batch_timeout(len(batch_requests)),
        )

        # Process results
        # Collect texts for batch emotion extraction
        texts_for_emotions = []
        action_start_idx = len(actions)

        for i, res_txt in enumerate(results):
            pending_item = batchable_posts[i]
            (
                agent_id,
                cluster_id,
                _future,
                topic,
                _item_day,
                _item_slot,
                _agent_attrs,
                image_id,
            ) = unpack_post_item(pending_item)

            # Validate response
            res_txt = self.response_parser.parse_text_response(res_txt, default="")
            if not res_txt or not res_txt.strip():
                self.logger.warning(
                    f"Empty or whitespace-only vLLM batch post response for agent {agent_id}, skipping"
                )
                continue

            # Track LLM usage
            if self.cost_tracker:
                output_tokens = len(res_txt) // CHARS_PER_TOKEN
                self.cost_tracker.record_call("generate_post", PROMPT_TOKENS_POST, output_tokens)

            res_txt = self._strip_invalid_mentions(res_txt)
            # Create action (same logic as standard gather)
            action = ActionDTO(agent_id, cluster_id, "POST", content=res_txt)
            if image_id:
                action.image_id = image_id

            # Handle topic/article assignment
            if topic:
                try:
                    uuid.UUID(topic)
                    action.article_id = topic
                    self.logger.info(
                        f"vLLM batch post for agent {agent_id}: article_id={topic}, content_len={len(res_txt)}"
                    )
                except ValueError:
                    action.topic = topic
                    self.logger.info(
                        f"vLLM batch post for agent {agent_id}: topic={topic}, content_len={len(res_txt)}"
                    )
            else:
                self.logger.info(
                    f"vLLM batch post for agent {agent_id}: NO article_id/topic, content_len={len(res_txt)}"
                )

            # Annotate the post text (without emotions for now if vLLM)
            annotations = annotate_text(
                res_txt,
                enable_sentiment=self.enable_sentiment,
                enable_toxicity=self.enable_toxicity,
                perspective_api_key=self.perspective_api_key,
                enable_emotions=False,  # Disable for now, will batch extract later
                llm_handle=self.llm,
            )

            # Collect text for batch emotion extraction if needed
            if self.enable_emotions:
                texts_for_emotions.append(res_txt)
            else:
                annotations["emotions"] = None

            action.annotations = annotations
            self.logger.info(
                f"vLLM batch post annotated for agent {agent_id}: has_sentiment={bool(annotations.get('sentiment'))}, has_toxicity={bool(annotations.get('toxicity'))}"
            )

            actions.append(action)

        # Batch extract emotions if any texts collected
        if texts_for_emotions:
            self._batch_extract_and_update_emotions(texts_for_emotions, action_start_idx, actions)

    def gather_pending_llm_reactions(
        self,
        pending_llm_reactions: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        Gather and resolve all pending LLM reaction/comment/share generation calls.

        Args:
            pending_llm_reactions: List of tuples:
                - (agent_id, cluster_id, target_post_id, future) for regular reactions/comments (old format)
                - (agent_id, cluster_id, target_post_id, future, mention_id) for replies to mentions (old format)
                - (agent_id, cluster_id, target_post_id, future, "SHARE") for share with commentary (old format)
                - (agent_id, cluster_id, target_post_id, future, metadata_dict) for batching (new format)
            actions: List to append resolved reaction/comment/share actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates [(agent_id, cluster_id, author_id, post_content, is_llm)]
        """
        secondary_follow_candidates = []

        if not pending_llm_reactions:
            return secondary_follow_candidates

        self.logger.info(
            f"[REPLY] Gathering {len(pending_llm_reactions)} pending LLM reactions/comments"
        )

        # Check if using vLLM backend for batch inference
        use_vllm_batching = self._is_vllm_backend()

        if use_vllm_batching:
            self.logger.info(f"Using vLLM batch inference for reactions/comments")
            return self._gather_reactions_with_vllm_batch(
                pending_llm_reactions, actions, calculate_opinion_updates_fn
            )
        else:
            self.logger.debug(f"Using standard scatter/gather for reactions/comments (Ollama)")
            return self._gather_reactions_standard(
                pending_llm_reactions, actions, calculate_opinion_updates_fn
            )

    def _search_text_request(self, cluster_id, post_id, context: Dict[str, Any], kind: str):
        """Arguments to write the comment or the share commentary of a searched post."""
        post_data = context.get("post_data") or {}
        author_name = "Someone"
        author_id = post_data.get("user_id")
        if author_id:
            author = ray.get(self.server.get_user.remote(author_id, client_id=self.client_id))
            if author:
                author_name = author.get("username", "Someone")
        request = {
            "cluster_id": cluster_id,
            "post_content": context.get("post_content", ""),
            "agent_attrs": context.get("agent_attrs"),
            "author_name": author_name,
        }
        if kind == "COMMENT":
            request["agent_attrs"] = context.get("comment_attrs") or context.get("agent_attrs")
            request["thread_context"] = ray.get(
                self.server.get_thread_context.remote(
                    post_id, context.get("max_thread_length", 5), client_id=self.client_id
                )
            )
            if context.get("reply_memory"):
                request["agent_attrs"] = context["reply_memory"](
                    dict(request["agent_attrs"] or {}), author_name, request["thread_context"]
                )
        return request

    @staticmethod
    def _usable_search_text(text: Any) -> str:
        """The generated text, or "" when the model gave none or only the name of an action."""
        text = str(text or "").strip()
        if text.upper() in REACTION_TYPES or text.upper() in ("COMMENT", "SHARE"):
            return ""
        return text

    def _write_search_texts(self, pending, future_to_index, results):
        """
        Replace the COMMENT and SHARE decisions taken after a search with the generated text.

        Returns the new results and the positions (in ``pending``) of the shares. A decision whose
        text cannot be written becomes IGNORE, so that the word is never published.
        """
        results = list(results)
        shares = set()
        calls = []
        for result_idx, decision in enumerate(results):
            i = future_to_index[result_idx]
            item = pending[i]
            context = item[4] if len(item) > 4 and isinstance(item[4], dict) else {}
            kind = str(decision or "").upper()
            if context.get("type") != "search_decision" or kind not in ("COMMENT", "SHARE"):
                continue
            results[result_idx] = "IGNORE"
            try:
                request = self._search_text_request(item[1], item[2], context, kind)
                actor = self._get_llm_actor(item[0])
                args = [
                    request["cluster_id"],
                    request["post_content"],
                    request["agent_attrs"],
                    request["author_name"],
                ]
                if kind == "COMMENT":
                    future = actor.generate_comment.remote(*args, request["thread_context"])
                else:
                    future = actor.generate_share_commentary.remote(*args)
                calls.append((result_idx, i, kind, future))
            except Exception as e:
                self.logger.warning(f"Could not request the {kind} text for agent {item[0]}: {e}")

        # All the requests are sent before the first one is awaited
        for result_idx, i, kind, future in calls:
            try:
                text = self._usable_search_text(ray.get(future))
            except Exception as e:
                self.logger.warning(f"Failed to generate the {kind} text: {e}")
                continue
            if text:
                results[result_idx] = text
                if kind == "SHARE":
                    shares.add(i)
        return results, shares

    def _write_search_texts_batch(self, searches, decisions) -> Dict[int, str]:
        """Batch counterpart of _write_search_texts: {position: text} for comments and shares."""
        texts: Dict[int, str] = {}
        for kind, method in (
            ("COMMENT", "generate_comment_batch"),
            ("SHARE", "generate_share_commentary_batch"),
        ):
            positions = [i for i, d in enumerate(decisions) if str(d or "").upper() == kind]
            if not positions:
                continue
            try:
                requests = [
                    self._search_text_request(searches[i][1], searches[i][2], searches[i][4], kind)
                    for i in positions
                ]
                agent_id = searches[positions[0]][0]

                def call(chunk, method=method, agent_id=agent_id):
                    return getattr(self._get_llm_actor(agent_id), method).remote(chunk)

                generated = self._resolve_vllm_request_batches(
                    batch_requests=requests,
                    batch_call_fn=call,
                    single_call_fn=lambda request, call=call: call([request]),
                    error_message=f"vLLM batch {kind.lower()} text after a search",
                    timeout_seconds=self._resolve_vllm_batch_timeout(len(requests)),
                )
            except Exception as e:
                self.logger.error(f"Failed to generate the {kind} texts after a search: {e}")
                continue
            for i, text in zip(positions, generated):
                text = self._usable_search_text(text)
                if text:
                    texts[i] = text
        return texts

    def _request_share_commentaries(self, pending, future_to_index, results) -> Dict[int, Tuple]:
        """{result position: (post, future)} for the decisions that are a plain SHARE."""
        requests = {}
        for result_idx, decision in enumerate(results):
            if not decision or decision.upper() != "SHARE":
                continue
            item = pending[future_to_index[result_idx]]
            a_id, cid, target = item[0], item[1], item[2]
            post_data = server_reads.get_post(self.server, target, client_id=self.client_id)
            post_content = post_data.get("tweet", "") if post_data else ""
            author_id = post_data.get("user_id") if post_data else None

            author_name = "Someone"
            if author_id:
                author_user = ray.get(
                    self.server.get_user.remote(author_id, client_id=self.client_id)
                )
                if author_user:
                    author_name = author_user.get("username", "Someone")

            future = None
            try:
                future = self._get_llm_actor(a_id).generate_share_commentary.remote(
                    cid, post_content, {"name": f"Agent_{a_id}"}, author_name
                )
            except Exception as e:
                self.logger.warning(f"Could not request the share commentary for {a_id}: {e}")
            requests[result_idx] = (post_data, future)
        return requests

    def _resolve_deferred_emotions(self, actions: List[ActionDTO]) -> None:
        """Wait for the emotion requests left pending by annotate_text(defer_emotions=True)."""
        for action in actions:
            annotations = getattr(action, "annotations", None)
            if not isinstance(annotations, dict):
                continue
            pending = annotations.get("emotions")
            if pending is None or isinstance(pending, (list, tuple, dict, str)):
                continue
            try:
                annotations["emotions"] = ray.get(pending) or []
            except Exception as e:
                self.logger.warning(f"Emotion extraction failed: {e}")
                annotations["emotions"] = []

    def _gather_reactions_standard(
        self,
        pending_llm_reactions: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        Standard scatter/gather pattern for Ollama backend (default).

        Args:
            pending_llm_reactions: List of pending reaction tuples
            actions: List to append resolved reaction/comment/share actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates
        """
        secondary_follow_candidates = []

        # Count how many are mention replies
        mention_replies = sum(
            1 for r in pending_llm_reactions if len(r) > 4 and not isinstance(r[4], dict)
        )
        if mention_replies > 0:
            self.logger.info(f"[REPLY] {mention_replies} of these are mention replies")

        # Phase 3: Use batch_handler with retry logic for robustness
        # Filter out None futures (used for vLLM batching placeholders)
        futures = [r[3] for r in pending_llm_reactions if r[3] is not None]

        if not futures:
            # All futures are None - shouldn't happen in standard path
            self.logger.warning("No valid futures in standard reaction gather, skipping")
            return secondary_follow_candidates

        results = self.retry_handler.retry_with_backoff(
            self.batch_handler.gather_futures,
            futures,
            error_message="Gathering LLM reaction futures",
        )  # Blocks once for ALL reactions/comments with automatic retries

        # Create mapping from non-None futures back to pending items
        future_to_index = {}
        result_index = 0
        for i, reaction_tuple in enumerate(pending_llm_reactions):
            if reaction_tuple[3] is not None:
                future_to_index[result_index] = i
                result_index += 1

        # A search decision only names the action: write the text of the comments and shares
        results, shared_searches = self._write_search_texts(
            pending_llm_reactions, future_to_index, results
        )

        share_requests = self._request_share_commentaries(
            pending_llm_reactions, future_to_index, results
        )

        for result_idx, res_act in enumerate(results):
            i = future_to_index[result_idx]
            # Phase 3: Track LLM usage
            if self.cost_tracker and res_act:
                # Estimate tokens based on response type
                if (
                    res_act.upper() in REACTION_TYPES
                    or res_act.upper() in REPORT_TYPES
                    or res_act.upper() == "SHARE"
                ):
                    # Simple reaction - minimal tokens
                    output_tokens = REACTION_OUTPUT_TOKENS
                else:
                    # Comment/share commentary - count actual content
                    output_tokens = len(res_act) // CHARS_PER_TOKEN
                self.cost_tracker.record_call(
                    "generate_comment", PROMPT_TOKENS_COMMENT, output_tokens
                )
            # Handle tuples of varying lengths:
            # 4-element: (agent_id, cluster_id, target_post_id, future) - regular comment/reaction
            # 5-element: (agent_id, cluster_id, target_post_id, future, mention_id_or_action_type)
            #   - If 5th element is a UUID string -> mention_id (reply to mention)
            #   - If 5th element is "SHARE" -> action_type (share with commentary)
            reaction_tuple = pending_llm_reactions[i]
            a_id = reaction_tuple[0]
            cid = reaction_tuple[1]
            target = reaction_tuple[2]

            # Check 5th element: mention_id or action_type
            mention_id = None
            action_type_override = "SHARE" if i in shared_searches else None
            if len(reaction_tuple) > 4:
                fifth_element = reaction_tuple[4]
                # Check if it's a dict (new metadata format from vLLM batching)
                if isinstance(fifth_element, dict):
                    # Extract mention_id from metadata dict if present
                    mention_id = fifth_element.get("mention_id")
                    # A share carries its type here (otherwise it would be saved as a comment)
                    action_type_override = fifth_element.get("action_type", action_type_override)
                # Check if it's "SHARE" action type string (old format)
                elif fifth_element == "SHARE":
                    action_type_override = "SHARE"
                else:
                    # Backward compatibility: Assume it's a mention_id string (old format)
                    mention_id = fifth_element

            # Check if result is a comment/share commentary (text) or a reaction type
            if res_act.upper() in REPORT_TYPES:
                report_type = "toxic" if res_act.upper() == "REPORT_TOXIC" else "offensive"
                self.logger.debug(f"[REPLY] LLM generated report for agent {a_id}: {report_type}")
                action = ActionDTO(
                    a_id,
                    cid,
                    "REPORT",
                    target_post_id=target,
                    report_type=report_type,
                )
                actions.append(action)
            elif res_act and res_act.upper() not in REACTION_TYPES:
                # Validate content is not empty or whitespace-only
                if not res_act.strip():
                    self.logger.warning(
                        f"Empty or whitespace-only LLM comment/share for agent {a_id}, skipping"
                    )
                    continue

                res_act = self._strip_invalid_mentions(res_act)

                # This is comment/share commentary text from LLM
                # Determine action type: SHARE (with commentary) or COMMENT
                determined_action_type = action_type_override if action_type_override else "COMMENT"

                self.logger.debug(
                    f"[REPLY] LLM generated {determined_action_type} for agent {a_id}: "
                    f"'{res_act[:50]}...' (is_mention_reply: {mention_id is not None})"
                )

                # Annotate the text
                annotations = annotate_text(
                    res_act,
                    enable_sentiment=self.enable_sentiment,
                    enable_toxicity=self.enable_toxicity,
                    perspective_api_key=self.perspective_api_key,
                    enable_emotions=self.enable_emotions,
                    llm_handle=self.llm,
                    defer_emotions=True,
                )
                self.logger.info(
                    f"LLM {determined_action_type}annotated for agent {a_id}: has_sentiment={bool( annotations.get('sentiment'))}, has_toxicity={bool( annotations.get('toxicity'))}, has_emotions={bool( annotations.get('emotions'))}, hashtags={len( annotations.get( 'hashtags', []))}, mentions={len( annotations.get( 'mentions', []))}"
                )

                # Calculate opinion updates
                post_data = server_reads.get_post(self.server, target, client_id=self.client_id)
                updated_opinions = None
                if post_data:
                    updated_opinions = calculate_opinion_updates_fn(a_id, target, post_data)

                action = ActionDTO(
                    a_id,
                    cid,
                    determined_action_type,
                    content=res_act,
                    target_post_id=target,
                    annotations=annotations,
                    updated_opinions=updated_opinions,
                )
                actions.append(action)

                # If this was a reply to a mention, mark it as replied
                if mention_id:
                    self.logger.info(
                        f"[REPLY] Marking mention {mention_id} as replied for agent {a_id}"
                    )
                    ray.get(self.server.mark_mention_replied.remote(mention_id))
                    self.logger.info(
                        f"[REPLY] Successfully marked mention {mention_id} as replied (LLM)"
                    )

                # Track for secondary follow
                if post_data:
                    secondary_follow_candidates.append(
                        (a_id, cid, post_data.get("user_id"), post_data.get("tweet", ""), True)
                    )
            elif res_act.upper() != "IGNORE":
                # This is a reaction type (or SHARE)
                self.logger.debug(f"[REPLY] LLM generated reaction for agent {a_id}: {res_act}")

                # Special handling for SHARE - generate share commentary
                if res_act.upper() == "SHARE":
                    post_data, share_future = share_requests[result_idx]
                    try:
                        if share_future is None:
                            raise RuntimeError("the request could not be sent")
                        share_content = self._strip_invalid_mentions(ray.get(share_future))
                    except Exception as e:
                        # Fallback to generic content if LLM call fails
                        self.logger.warning(
                            f"Failed to generate LLM share commentary for agent {a_id}: {e}. Using fallback."
                        )
                        share_content = f"Sharing from cluster {cid}"

                    # Calculate opinion updates for the share
                    updated_opinions = None
                    if post_data:
                        updated_opinions = calculate_opinion_updates_fn(a_id, target, post_data)

                    action = ActionDTO(
                        a_id,
                        cid,
                        res_act.upper(),
                        content=share_content,
                        target_post_id=target,
                        updated_opinions=updated_opinions,
                    )
                    self.logger.info(
                        f"search action: LLM agent {a_id} decided to SHARE with content",
                        extra={
                            "extra_data": {
                                "agent_id": a_id,
                                "action_type": "SHARE",
                                "target_post_id": target,
                            }
                        },
                    )
                    # Track for secondary follow (share action)
                    if post_data:
                        secondary_follow_candidates.append(
                            (a_id, cid, post_data.get("user_id"), post_data.get("tweet", ""), True)
                        )
                else:
                    # Regular reaction (LIKE, LOVE, LAUGH, ANGRY, SAD)
                    action = ActionDTO(a_id, cid, res_act, target_post_id=target)
                    # Track for secondary follow (read/reaction action)
                    post_data = server_reads.get_post(self.server, target, client_id=self.client_id)
                    if post_data:
                        secondary_follow_candidates.append(
                            (a_id, cid, post_data.get("user_id"), post_data.get("tweet", ""), True)
                        )

                actions.append(action)
            else:
                # IGNORE action - log for search action context
                self.logger.debug(
                    f"LLM agent {a_id} chose to IGNORE post {target}",
                    extra={
                        "extra_data": {
                            "agent_id": a_id,
                            "action_type": "IGNORE",
                            "target_post_id": target,
                        }
                    },
                )

        self._resolve_deferred_emotions(actions)
        return secondary_follow_candidates

    def _gather_reactions_with_vllm_batch(
        self,
        pending_llm_reactions: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        vLLM batch inference pattern for reactions/comments.

        Separates reactions into batchable (with metadata) and non-batchable,
        then processes them accordingly.

        Args:
            pending_llm_reactions: List of pending reaction tuples
            actions: List to append resolved actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates
        """
        secondary_follow_candidates = []

        # Separate into batchable and non-batchable
        batchable_comments = []
        batchable_shares = []
        batchable_reads = []
        batchable_searches = []
        non_batchable = []

        for reaction_tuple in pending_llm_reactions:
            # New format with metadata: (agent_id, cluster_id, target_post_id, future, metadata_dict)
            if len(reaction_tuple) >= 5 and isinstance(reaction_tuple[4], dict):
                metadata = reaction_tuple[4]
                if metadata.get("type") == "comment":
                    batchable_comments.append(reaction_tuple)
                elif metadata.get("type") == "share":
                    batchable_shares.append(reaction_tuple)
                elif metadata.get("type") == "read":
                    batchable_reads.append(reaction_tuple)
                elif "post_content" in metadata and "agent_attrs" in metadata:
                    # Search action (has post_content and agent_attrs but no type field)
                    batchable_searches.append(reaction_tuple)
                else:
                    non_batchable.append(reaction_tuple)
            else:
                # Old format - use standard gather
                non_batchable.append(reaction_tuple)

        # Process batchable comments with vLLM batch inference
        if batchable_comments:
            self.logger.info(
                f"Processing {len(batchable_comments)} comments with vLLM batch inference"
            )
            candidates = self._process_vllm_comment_batch(
                batchable_comments, actions, calculate_opinion_updates_fn
            )
            secondary_follow_candidates.extend(candidates)

        # Process batchable shares with vLLM batch inference
        if batchable_shares:
            self.logger.info(f"Processing {len(batchable_shares)} shares with vLLM batch inference")
            candidates = self._process_vllm_share_batch(
                batchable_shares, actions, calculate_opinion_updates_fn
            )
            secondary_follow_candidates.extend(candidates)

        # Process batchable reads (reaction decisions) with vLLM batch inference
        if batchable_reads:
            self.logger.info(
                f"Processing {len(batchable_reads)} read reactions with vLLM batch inference"
            )
            candidates = self._process_vllm_read_batch(
                batchable_reads, actions, calculate_opinion_updates_fn
            )
            secondary_follow_candidates.extend(candidates)

        # Process batchable searches (search action decisions) with vLLM batch inference
        if batchable_searches:
            self.logger.info(
                f"Processing {len(batchable_searches)} search actions with vLLM batch inference"
            )
            candidates = self._process_vllm_search_batch(
                batchable_searches, actions, calculate_opinion_updates_fn
            )
            secondary_follow_candidates.extend(candidates)

        # Process non-batchable with standard gather
        if non_batchable:
            self.logger.info(
                f"Processing {len(non_batchable)} reactions with standard gather (no metadata)"
            )
            candidates = self._gather_reactions_standard(
                non_batchable, actions, calculate_opinion_updates_fn
            )
            secondary_follow_candidates.extend(candidates)

        return secondary_follow_candidates

    def _process_vllm_comment_batch(
        self,
        batchable_comments: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        Process comments using vLLM's generate_comment_batch method.

        Args:
            batchable_comments: List of tuples with format (agent_id, cluster_id, target_post_id, future, metadata_dict)
            actions: List to append resolved actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates
        """
        secondary_follow_candidates = []

        # Build batch requests from metadata
        batch_requests = []
        for item in batchable_comments:
            agent_id, cluster_id, target_post, future, metadata = item
            batch_requests.append(
                {
                    "cluster_id": cluster_id,
                    "post_content": metadata.get("post_content", ""),
                    "agent_attrs": metadata.get("agent_attrs"),
                    "author_name": metadata.get("author_name", "Someone"),
                    "thread_context": metadata.get("thread_context"),
                }
            )

        # Get LLM actor for batch call (using YClient pattern)
        timeout_seconds = self._resolve_vllm_batch_timeout(len(batch_requests))

        self.logger.info(f"Calling generate_comment_batch for {len(batch_requests)} requests")
        self.logger.info(f"Waiting up to {timeout_seconds:.0f}s for vLLM batch comment generation")
        results = self._resolve_vllm_request_batches(
            batch_requests=batch_requests,
            batch_call_fn=lambda requests: self._get_llm_actor(
                batchable_comments[0][0]
            ).generate_comment_batch.remote(requests),
            single_call_fn=lambda request: self._get_llm_actor(
                batchable_comments[0][0]
            ).generate_comment.remote(
                request["cluster_id"],
                request.get("post_content", ""),
                request.get("agent_attrs"),
                request.get("author_name", "Someone"),
                request.get("thread_context"),
            ),
            error_message="vLLM batch comment generation",
            timeout_seconds=timeout_seconds,
        )

        # Process results
        # Collect texts for batch emotion extraction
        texts_for_emotions = []
        action_start_idx = len(actions)  # Track where new actions start

        # Collect opinion evaluation requests for batch processing
        opinion_requests = []

        for i, comment_text in enumerate(results):
            item = batchable_comments[i]
            agent_id = item[0]
            cluster_id = item[1]
            target_post = item[2]

            # Validate comment text is not empty or whitespace-only
            if not comment_text or not comment_text.strip():
                self.logger.warning(
                    f"Empty or whitespace-only vLLM batch comment for agent {agent_id}, skipping"
                )
                continue

            # Track LLM usage
            if self.cost_tracker:
                output_tokens = len(comment_text) // CHARS_PER_TOKEN
                self.cost_tracker.record_call(
                    "generate_comment", PROMPT_TOKENS_COMMENT, output_tokens
                )

            comment_text = self._strip_invalid_mentions(comment_text)
            # Annotate the comment text (without emotions for now if vLLM)
            annotations = annotate_text(
                comment_text,
                enable_sentiment=self.enable_sentiment,
                enable_toxicity=self.enable_toxicity,
                perspective_api_key=self.perspective_api_key,
                enable_emotions=False,  # Disable for now, will batch extract later
                llm_handle=self.llm,
            )

            # Collect text for batch emotion extraction if needed
            if self.enable_emotions:
                texts_for_emotions.append(comment_text)
            else:
                annotations["emotions"] = None

            # Defer opinion updates for batch processing (store post data for later)
            post_data = server_reads.get_post(self.server, target_post, client_id=self.client_id)
            updated_opinions = None
            if post_data:
                # Check if we should defer opinion evaluation for batching
                # Store parameters for batch evaluation instead of calling now
                opinion_requests.append(
                    {
                        "agent_id": agent_id,
                        "target_post": target_post,
                        "post_data": post_data,
                        "action_index": len(actions),  # Track which action this belongs to
                    }
                )

            # Check if this was a reply to a mention (has mention_id in metadata)
            metadata = item[4]
            mention_id = metadata.get("mention_id")
            if mention_id:
                self.logger.info(
                    f"[REPLY] Marking mention {mention_id} as replied for agent {agent_id}"
                )
                ray.get(self.server.mark_mention_replied.remote(mention_id))
                self.logger.info(
                    f"[REPLY] Successfully marked mention {mention_id} as replied (vLLM batch)"
                )

            # Create action (opinions will be added later via batch processing)
            action = ActionDTO(
                agent_id,
                cluster_id,
                "COMMENT",
                content=comment_text,
                target_post_id=target_post,
                annotations=annotations,
                updated_opinions=None,  # Will be updated by batch processing
            )
            actions.append(action)

            # Track for secondary follow
            if post_data:
                secondary_follow_candidates.append(
                    (
                        agent_id,
                        cluster_id,
                        post_data.get("user_id"),
                        post_data.get("tweet", ""),
                        True,
                    )
                )

        # Batch extract emotions if any texts collected
        if texts_for_emotions:
            self._batch_extract_and_update_emotions(texts_for_emotions, action_start_idx, actions)

        # Batch evaluate opinions if any requests collected
        if opinion_requests:
            self._batch_evaluate_and_update_opinions(
                opinion_requests, actions, calculate_opinion_updates_fn
            )

        return secondary_follow_candidates

    def _process_vllm_share_batch(
        self,
        batchable_shares: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        Process shares using vLLM's generate_share_commentary batch method.

        Args:
            batchable_shares: List of tuples with format (agent_id, cluster_id, target_post_id, future, metadata_dict)
            actions: List to append resolved actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates
        """
        secondary_follow_candidates = []

        # Build batch requests from metadata (shares use similar format to comments)
        batch_requests = []
        for item in batchable_shares:
            agent_id, cluster_id, target_post, future, metadata = item
            batch_requests.append(
                {
                    "cluster_id": cluster_id,
                    "post_content": metadata.get("post_content", ""),
                    "agent_attrs": metadata.get("agent_attrs"),
                    "author_name": metadata.get("author_name", "Someone"),
                }
            )

        # Get LLM actor for batch call (using YClient pattern)
        timeout_seconds = self._resolve_vllm_batch_timeout(len(batch_requests))

        self.logger.info(
            f"Calling generate_share_commentary_batch for {len(batch_requests)} share requests"
        )
        self.logger.info(
            f"Waiting up to {timeout_seconds:.0f}s for vLLM batch share commentary generation"
        )
        results = self._resolve_vllm_request_batches(
            batch_requests=batch_requests,
            batch_call_fn=lambda requests: self._get_llm_actor(
                batchable_shares[0][0]
            ).generate_share_commentary_batch.remote(requests),
            single_call_fn=lambda request: self._get_llm_actor(
                batchable_shares[0][0]
            ).generate_share_commentary.remote(
                request["cluster_id"],
                request.get("post_content", ""),
                request.get("agent_attrs"),
                request.get("author_name", "Someone"),
            ),
            error_message="vLLM batch share commentary generation",
            timeout_seconds=timeout_seconds,
        )

        # Process results
        # Collect texts for batch emotion extraction
        texts_for_emotions = []
        action_start_idx = len(actions)

        # Collect opinion evaluation requests for batch processing
        opinion_requests = []

        for i, share_text in enumerate(results):
            item = batchable_shares[i]
            agent_id = item[0]
            cluster_id = item[1]
            target_post = item[2]

            # Validate share text is not empty or whitespace-only
            if not share_text or not share_text.strip():
                self.logger.warning(
                    f"Empty or whitespace-only vLLM batch share commentary for agent {agent_id}, skipping"
                )
                continue

            # Track LLM usage
            if self.cost_tracker:
                output_tokens = len(share_text) // CHARS_PER_TOKEN
                self.cost_tracker.record_call(
                    "generate_share_commentary", PROMPT_TOKENS_COMMENT, output_tokens
                )

            share_text = self._strip_invalid_mentions(share_text)
            # Annotate the share commentary text (without emotions for now if vLLM)
            annotations = annotate_text(
                share_text,
                enable_sentiment=self.enable_sentiment,
                enable_toxicity=self.enable_toxicity,
                perspective_api_key=self.perspective_api_key,
                enable_emotions=False,  # Disable for now, will batch extract later
                llm_handle=self.llm,
            )

            # Collect text for batch emotion extraction if needed
            if self.enable_emotions:
                texts_for_emotions.append(share_text)
            else:
                annotations["emotions"] = None

            self.logger.info(
                f"vLLM batch share annotated for agent {agent_id}: has_sentiment={bool(annotations.get('sentiment'))}, has_toxicity={bool(annotations.get('toxicity'))}"
            )

            # Defer opinion updates for batch processing
            post_data = server_reads.get_post(self.server, target_post, client_id=self.client_id)
            updated_opinions = None
            if post_data:
                # Store parameters for batch evaluation
                opinion_requests.append(
                    {
                        "agent_id": agent_id,
                        "target_post": target_post,
                        "post_data": post_data,
                        "action_index": len(actions),
                    }
                )

            # Create SHARE action (opinions will be added later via batch processing)
            action = ActionDTO(
                agent_id,
                cluster_id,
                "SHARE",
                content=share_text,
                target_post_id=target_post,
                annotations=annotations,
                updated_opinions=None,  # Will be updated by batch processing
            )
            actions.append(action)

            # Track for secondary follow
            if post_data:
                secondary_follow_candidates.append(
                    (
                        agent_id,
                        cluster_id,
                        post_data.get("user_id"),
                        post_data.get("tweet", ""),
                        True,
                    )
                )

        # Batch extract emotions if any texts collected
        if texts_for_emotions:
            self._batch_extract_and_update_emotions(texts_for_emotions, action_start_idx, actions)

        # Batch evaluate opinions if any requests collected
        if opinion_requests:
            self._batch_evaluate_and_update_opinions(
                opinion_requests, actions, calculate_opinion_updates_fn
            )

        return secondary_follow_candidates

    def _process_vllm_read_batch(
        self,
        batchable_reads: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        Process read reactions (LIKE, LOVE, etc.) using vLLM's decide_reaction_batch method.

        Args:
            batchable_reads: List of tuples with format (agent_id, cluster_id, target_post_id, future, metadata_dict)
            actions: List to append resolved actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates
        """
        secondary_follow_candidates = []

        # Build batch requests from metadata
        batch_requests = []
        for item in batchable_reads:
            agent_id, cluster_id, target_post, future, metadata = item
            batch_requests.append(
                {
                    "cluster_id": cluster_id,
                    "post_content": metadata.get("post_content", ""),
                    "agent_attrs": metadata.get("agent_attrs"),
                }
            )

        # Get LLM actor for batch call (using YClient pattern)
        timeout_seconds = self._resolve_vllm_batch_timeout(len(batch_requests))

        self.logger.info(
            f"Calling generate_read_reaction_batch for {len(batch_requests)} read requests"
        )
        self.logger.info(
            f"Waiting up to {timeout_seconds:.0f}s for vLLM batch read reaction generation"
        )
        results = self._resolve_vllm_request_batches(
            batch_requests=batch_requests,
            batch_call_fn=lambda requests: self._get_llm_actor(
                batchable_reads[0][0]
            ).generate_read_reaction_batch.remote(requests),
            single_call_fn=lambda request: self._get_llm_actor(
                batchable_reads[0][0]
            ).generate_read_reaction.remote(
                request["cluster_id"],
                request.get("post_content", ""),
                request.get("agent_attrs"),
            ),
            error_message="vLLM batch read reaction generation",
            timeout_seconds=timeout_seconds,
        )

        # Process results
        # Collect texts for batch emotion extraction (only for comments generated by reads)
        texts_for_emotions = []
        comment_action_indices = []  # Track which actions are comments that need emotions

        # Collect opinion evaluation requests for batch processing
        opinion_requests = []

        for i, reaction_type in enumerate(results):
            item = batchable_reads[i]
            agent_id = item[0]
            cluster_id = item[1]
            target_post = item[2]

            # Track LLM usage
            if self.cost_tracker:
                if (
                    reaction_type.upper() in REACTION_TYPES
                    or reaction_type.upper() in REPORT_TYPES
                    or reaction_type.upper() == "SHARE"
                ):
                    output_tokens = REACTION_OUTPUT_TOKENS
                else:
                    # Comment text
                    output_tokens = len(reaction_type) // CHARS_PER_TOKEN
                self.cost_tracker.record_call(
                    "generate_read_reaction", PROMPT_TOKENS_COMMENT, output_tokens
                )

            # Validate response
            reaction_type = self.response_parser.parse_text_response(
                reaction_type, default="IGNORE"
            )
            # A read offers reactions only: a bare action name is not the text of a comment
            if reaction_type and reaction_type.upper() in ("COMMENT", "SHARE"):
                reaction_type = "IGNORE"
            if (
                reaction_type
                and reaction_type.upper() not in REACTION_TYPES
                and reaction_type.upper() not in REPORT_TYPES
                and reaction_type.upper() != "SHARE"
            ):
                reaction_type = self._strip_invalid_mentions(reaction_type)

            # Handle different reaction types
            if reaction_type.upper() in REPORT_TYPES:
                report_type = "toxic" if reaction_type.upper() == "REPORT_TOXIC" else "offensive"
                self.logger.debug(
                    f"[READ] LLM generated report for agent {agent_id}: {report_type}"
                )
                action = ActionDTO(
                    agent_id,
                    cluster_id,
                    "REPORT",
                    target_post_id=target_post,
                    report_type=report_type,
                )
                actions.append(action)
            elif reaction_type and reaction_type.upper() not in REACTION_TYPES:
                # This is comment text from LLM - treat as COMMENT action
                self.logger.debug(
                    f"[READ] LLM generated comment for agent {agent_id}: '{reaction_type[:50]}...'"
                )

                reaction_type = self._strip_invalid_mentions(reaction_type)

                # Annotate the comment text (without emotions for now if vLLM)
                annotations = annotate_text(
                    reaction_type,
                    enable_sentiment=self.enable_sentiment,
                    enable_toxicity=self.enable_toxicity,
                    perspective_api_key=self.perspective_api_key,
                    enable_emotions=False,  # Disable for now, will batch extract later
                    llm_handle=self.llm,
                )

                # Collect text for batch emotion extraction if needed
                if self.enable_emotions:
                    texts_for_emotions.append(reaction_type)
                    comment_action_indices.append(len(actions))  # Track action index
                else:
                    annotations["emotions"] = None

                # Defer opinion updates for batch processing
                post_data = server_reads.get_post(
                    self.server, target_post, client_id=self.client_id
                )
                updated_opinions = None
                if post_data:
                    # Store parameters for batch evaluation
                    opinion_requests.append(
                        {
                            "agent_id": agent_id,
                            "target_post": target_post,
                            "post_data": post_data,
                            "action_index": len(actions),
                        }
                    )

                action = ActionDTO(
                    agent_id,
                    cluster_id,
                    "COMMENT",
                    content=reaction_type,
                    target_post_id=target_post,
                    annotations=annotations,
                    updated_opinions=None,  # Will be updated by batch processing
                )
                actions.append(action)

                # Track for secondary follow
                if post_data:
                    secondary_follow_candidates.append(
                        (
                            agent_id,
                            cluster_id,
                            post_data.get("user_id"),
                            post_data.get("tweet", ""),
                            True,
                        )
                    )
            elif reaction_type.upper() == "SHARE":
                # SHARE reaction - would need share commentary, but for now just note it
                # This is handled separately by share_generator typically
                self.logger.debug(f"[READ] LLM decided to SHARE for agent {agent_id}")
                # Note: Real share implementation would call generate_share_commentary
                # For now, skip or create simple share
                pass
            elif reaction_type.upper() in REACTION_TYPES and reaction_type.upper() != "IGNORE":
                # Simple reaction (LIKE, LOVE, etc.)
                self.logger.debug(
                    f"[READ] LLM generated reaction for agent {agent_id}: {reaction_type}"
                )

                # Defer opinion updates for batch processing
                post_data = server_reads.get_post(
                    self.server, target_post, client_id=self.client_id
                )
                updated_opinions = None
                if post_data:
                    # Store parameters for batch evaluation
                    opinion_requests.append(
                        {
                            "agent_id": agent_id,
                            "target_post": target_post,
                            "post_data": post_data,
                            "action_index": len(actions),
                        }
                    )

                action = ActionDTO(
                    agent_id,
                    cluster_id,
                    reaction_type.upper(),
                    target_post_id=target_post,
                    updated_opinions=None,  # Will be updated by batch processing
                )
                actions.append(action)

                # Track for secondary follow (simple reaction)
                if post_data:
                    secondary_follow_candidates.append(
                        (
                            agent_id,
                            cluster_id,
                            post_data.get("user_id"),
                            post_data.get("tweet", ""),
                            True,
                        )
                    )
            else:
                # IGNORE or unrecognized - skip
                self.logger.debug(f"[READ] Agent {agent_id} chose to IGNORE")

        # Batch extract emotions if any texts collected (only for comments)
        if texts_for_emotions:
            # Call batch extraction with specific action indices
            try:
                llm_actor = self._get_llm_actor()
                if hasattr(llm_actor, "extract_emotions_batch"):
                    self.logger.info(
                        f"Batch extracting emotions for {len(texts_for_emotions)} read comment texts"
                    )
                    results = self._batch_emotions(
                        texts_for_emotions, "vLLM batch emotion extraction for read comments"
                    )
                    # Update actions with extracted emotions
                    for i, emotions in enumerate(results):
                        action_idx = comment_action_indices[i]
                        if action_idx < len(actions) and hasattr(
                            actions[action_idx], "annotations"
                        ):
                            actions[action_idx].annotations["emotions"] = (
                                emotions if emotions else []
                            )
                else:
                    # Fallback to individual extraction
                    for i, text in enumerate(texts_for_emotions):
                        emotion_future = llm_actor.extract_emotions.remote(text)
                        emotions = ray.get(emotion_future)
                        action_idx = comment_action_indices[i]
                        if action_idx < len(actions) and hasattr(
                            actions[action_idx], "annotations"
                        ):
                            actions[action_idx].annotations["emotions"] = (
                                emotions if emotions else []
                            )
            except Exception as e:
                self.logger.error(f"Failed to batch extract emotions for read comments: {e}")
                for action_idx in comment_action_indices:
                    if action_idx < len(actions) and hasattr(actions[action_idx], "annotations"):
                        actions[action_idx].annotations["emotions"] = []

        # Batch evaluate opinions if any requests collected
        if opinion_requests:
            self._batch_evaluate_and_update_opinions(
                opinion_requests, actions, calculate_opinion_updates_fn
            )

        return secondary_follow_candidates

    def _process_vllm_search_batch(
        self,
        batchable_searches: List[Tuple],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> List[Tuple]:
        """
        Process search action decisions using vLLM's generate_search_action_batch method.

        Converts LLM decisions (COMMENT/SHARE/LIKE/etc) into appropriate ActionDTOs.

        Args:
            batchable_searches: List of tuples with format (agent_id, cluster_id, target_post_id, future, metadata_dict)
            actions: List to append resolved actions to
            calculate_opinion_updates_fn: Function to calculate opinion updates

        Returns:
            List of secondary follow candidates
        """
        secondary_follow_candidates = []

        # Build batch requests from metadata
        batch_requests = []
        for item in batchable_searches:
            agent_id, cluster_id, target_post, future, metadata = item
            batch_requests.append(
                {
                    "cluster_id": cluster_id,
                    "post_content": metadata.get("post_content", ""),
                    "agent_attrs": metadata.get("agent_attrs"),
                }
            )

        # Get LLM actor for batch call
        timeout_seconds = self._resolve_vllm_batch_timeout(len(batch_requests))

        # Call generate_search_action_batch
        self.logger.info(
            f"Calling generate_search_action_batch for {len(batch_requests)} search requests"
        )
        self.logger.info(
            f"Waiting up to {timeout_seconds:.0f}s for vLLM batch search action decision"
        )
        results = self._resolve_vllm_request_batches(
            batch_requests=batch_requests,
            batch_call_fn=lambda requests: self._get_llm_actor(
                batchable_searches[0][0]
            ).generate_search_action_batch.remote(requests),
            single_call_fn=lambda request: self._get_llm_actor(
                batchable_searches[0][0]
            ).generate_search_action_batch.remote([request]),
            error_message="vLLM batch search action decision",
            timeout_seconds=timeout_seconds,
        )

        # Process results - convert action decisions to ActionDTOs
        # Collect texts for batch emotion extraction (only for comments/shares)
        texts_for_emotions = []
        action_indices_for_emotions = []

        # Collect opinion evaluation requests for batch processing
        opinion_requests = []

        search_texts = self._write_search_texts_batch(batchable_searches, results)

        for i, action_decision in enumerate(results):
            item = batchable_searches[i]
            agent_id = item[0]
            cluster_id = item[1]
            target_post = item[2]
            metadata = item[4]
            post_data = metadata.get("post_data")

            action_decision = action_decision.upper()

            if action_decision in ("COMMENT", "SHARE") and i not in search_texts:
                self.logger.warning(
                    f"[SEARCH] No {action_decision} text for agent {agent_id}, skipping"
                )
                continue

            if action_decision == "COMMENT":
                comment_text = search_texts[i]
                comment_text = self._strip_invalid_mentions(comment_text)

                # Annotate the comment
                annotations = annotate_text(
                    comment_text,
                    enable_sentiment=self.enable_sentiment,
                    enable_toxicity=self.enable_toxicity,
                    perspective_api_key=self.perspective_api_key,
                    enable_emotions=False,  # Will batch extract later
                    llm_handle=self.llm,
                )

                # Collect for batch emotion extraction
                if self.enable_emotions:
                    texts_for_emotions.append(comment_text)
                    action_indices_for_emotions.append(len(actions))
                else:
                    annotations["emotions"] = None

                comment_text = self._strip_invalid_mentions(comment_text)

                # Store for batch opinion processing
                if post_data:
                    opinion_requests.append(
                        {
                            "agent_id": agent_id,
                            "target_post": target_post,
                            "post_data": post_data,
                            "action_index": len(actions),
                        }
                    )

                action = ActionDTO(
                    agent_id,
                    cluster_id,
                    "COMMENT",
                    content=comment_text,
                    target_post_id=target_post,
                    annotations=annotations,
                    updated_opinions=None,
                )
                actions.append(action)

                # Track for secondary follow
                if post_data:
                    secondary_follow_candidates.append(
                        (
                            agent_id,
                            cluster_id,
                            post_data.get("user_id"),
                            post_data.get("tweet", ""),
                            True,
                        )
                    )

            elif action_decision == "SHARE":
                share_text = search_texts[i]
                share_text = self._strip_invalid_mentions(share_text)

                # Annotate the share commentary
                annotations = annotate_text(
                    share_text,
                    enable_sentiment=self.enable_sentiment,
                    enable_toxicity=self.enable_toxicity,
                    perspective_api_key=self.perspective_api_key,
                    enable_emotions=False,  # Will batch extract later
                    llm_handle=self.llm,
                )

                # Collect for batch emotion extraction
                if self.enable_emotions:
                    texts_for_emotions.append(share_text)
                    action_indices_for_emotions.append(len(actions))
                else:
                    annotations["emotions"] = None

                share_text = self._strip_invalid_mentions(share_text)

                # Store for batch opinion processing
                if post_data:
                    opinion_requests.append(
                        {
                            "agent_id": agent_id,
                            "target_post": target_post,
                            "post_data": post_data,
                            "action_index": len(actions),
                        }
                    )

                action = ActionDTO(
                    agent_id,
                    cluster_id,
                    "SHARE",
                    content=share_text,
                    target_post_id=target_post,
                    annotations=annotations,
                    updated_opinions=None,
                )
                actions.append(action)

                # Track for secondary follow
                if post_data:
                    secondary_follow_candidates.append(
                        (
                            agent_id,
                            cluster_id,
                            post_data.get("user_id"),
                            post_data.get("tweet", ""),
                            True,
                        )
                    )

            elif action_decision in ["LIKE", "LOVE", "LAUGH", "ANGRY", "SAD"]:
                # Simple reaction
                # Store for batch opinion processing
                if post_data:
                    opinion_requests.append(
                        {
                            "agent_id": agent_id,
                            "target_post": target_post,
                            "post_data": post_data,
                            "action_index": len(actions),
                        }
                    )

                action = ActionDTO(
                    agent_id,
                    cluster_id,
                    action_decision,
                    target_post_id=target_post,
                    updated_opinions=None,
                )
                actions.append(action)

                # Track for secondary follow
                if post_data:
                    secondary_follow_candidates.append(
                        (
                            agent_id,
                            cluster_id,
                            post_data.get("user_id"),
                            post_data.get("tweet", ""),
                            True,
                        )
                    )
            else:
                # IGNORE or unrecognized - skip
                self.logger.debug(f"[SEARCH] Agent {agent_id} chose to {action_decision}")

        # Batch extract emotions if any texts collected
        if texts_for_emotions:
            self._batch_extract_and_update_emotions(
                texts_for_emotions, action_indices_for_emotions, actions
            )

        # Batch evaluate opinions if any requests collected
        if opinion_requests:
            self._batch_evaluate_and_update_opinions(
                opinion_requests, actions, calculate_opinion_updates_fn
            )

        return secondary_follow_candidates

    def gather_pending_llm_follows(
        self, pending_llm_follows: List[Tuple], actions: List[ActionDTO]
    ) -> None:
        """
        Gather and resolve all pending LLM follow decision calls.

        Args:
            pending_llm_follows: List of (agent_id, cluster_id, future) tuples
            actions: List to append resolved follow actions to
        """
        if not pending_llm_follows:
            return

        # Phase 3: Use batch_handler with retry logic for robustness
        futures = [f[2] for f in pending_llm_follows]
        results = self.retry_handler.retry_with_backoff(
            self.batch_handler.gather_futures,
            futures,
            error_message="Gathering LLM follow decision futures",
        )  # Blocks once for ALL follow decisions with automatic retries

        for i, target_user in enumerate(results):
            a_id, cid, _ = pending_llm_follows[i]

            # Phase 3: Track LLM usage
            if self.cost_tracker:
                # Follow decision - minimal output (user_id or None)
                output_tokens = 10
                self.cost_tracker.record_call("decide_follow", PROMPT_TOKENS_FOLLOW, output_tokens)

            # LLM returns user_id to follow or None to skip
            # Phase 3: validate response (target_user should be a user_id string or None)
            if target_user and isinstance(target_user, str):
                actions.append(ActionDTO(a_id, cid, "FOLLOW", target_user_id=target_user))

    def _batch_extract_and_update_emotions(
        self,
        texts: List[str],
        action_indices: Union[int, List[int]],
        actions: List[ActionDTO],
    ) -> None:
        """
        Batch extract emotions and update actions.

        Only used with vLLM batching to extract emotions for multiple texts at once.

        Args:
            texts: List of text strings to extract emotions from
            action_indices: Either an int (start index for consecutive actions) or List[int] (specific indices)
            actions: List of actions to update
        """
        if not texts:
            return

        try:
            # Check if vLLM backend supports batch emotion extraction
            llm_actor = self._get_llm_actor()
            if hasattr(llm_actor, "extract_emotions_batch"):
                self.logger.info(
                    f"Batch extracting emotions for {len(texts)} texts using extract_emotions_batch"
                )

                # Call batch emotion extraction
                results = self._batch_emotions(texts, "vLLM batch emotion extraction")

                self.logger.info(f"Successfully batch extracted emotions for {len(results)} texts")
            else:
                # Fallback to individual extraction for Ollama
                self.logger.info(
                    f"Extracting emotions individually for {len(texts)} texts (no batch support)"
                )
                results = []
                for text in texts:
                    emotion_future = llm_actor.extract_emotions.remote(text)
                    emotions = ray.get(emotion_future)
                    results.append(emotions if emotions else [])

            # Update actions with extracted emotions
            for i, emotions in enumerate(results):
                # Handle both int (consecutive) and list (specific indices)
                if isinstance(action_indices, int):
                    action_idx = action_indices + i
                else:
                    action_idx = action_indices[i]

                if action_idx < len(actions) and hasattr(actions[action_idx], "annotations"):
                    actions[action_idx].annotations["emotions"] = emotions if emotions else []

        except Exception as e:
            self.logger.error(f"Failed to batch extract emotions: {e}")
            # Set empty emotions on error
            for i in range(len(texts)):
                # Handle both int (consecutive) and list (specific indices)
                if isinstance(action_indices, int):
                    action_idx = action_indices + i
                else:
                    action_idx = action_indices[i]

                if action_idx < len(actions) and hasattr(actions[action_idx], "annotations"):
                    actions[action_idx].annotations["emotions"] = []

    def _batch_evaluate_and_update_opinions(
        self,
        opinion_requests: List[Dict],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> None:
        """
        Batch evaluate opinions and update actions.

        Only used with vLLM batching when LLM-based opinion dynamics is enabled.
        Provides parallel batching path that doesn't modify core opinion pipeline.

        Args:
            opinion_requests: List of dicts with agent_id, target_post, post_data, action_index
            actions: List of actions to update with evaluated opinions
            calculate_opinion_updates_fn: Function to calculate opinion updates
        """
        if not opinion_requests:
            return

        try:
            # Try true vLLM batching for llm_evaluation opinion dynamics first.
            # If requirements are not met, safely fall back to the standard path.
            opinion_manager = getattr(calculate_opinion_updates_fn, "__self__", None)
            opinion_config = (
                getattr(opinion_manager, "opinion_config", {}) if opinion_manager else {}
            )
            model_name = opinion_config.get("model_name", "bounded_confidence")

            llm_actor = self._get_llm_actor()
            supports_batch_eval = hasattr(llm_actor, "evaluate_opinion_batch")

            if model_name != "llm_evaluation" or not supports_batch_eval or opinion_manager is None:
                self._apply_standard_opinion_updates(
                    opinion_requests, actions, calculate_opinion_updates_fn
                )
                return

            from YSimulator.YClient.opinion_dynamics.llm_evaluation import Direction, shift_class
            from YSimulator.YClient.opinion_dynamics.utils import get_opinion_group

            params = opinion_config.get("parameters", {})
            evaluation_scope = params.get("evaluation_scope", "interlocutor_only")
            cold_start = params.get("cold_start", "neutral")
            opinion_groups = opinion_config.get("opinion_groups", {})

            if not opinion_groups:
                # Missing classes makes class-shift undefined; keep behavior safe.
                self._apply_standard_opinion_updates(
                    opinion_requests, actions, calculate_opinion_updates_fn
                )
                return

            batch_requests = []
            request_mappings = []
            action_topic_updates: Dict[int, Dict[str, float]] = {}

            for req in opinion_requests:
                agent_id = req["agent_id"]
                target_post = req["target_post"]
                post_data = req["post_data"] or {}
                action_idx = req["action_index"]
                parent_author_id = post_data.get("user_id")
                post_content = post_data.get("tweet") or post_data.get("text") or ""

                if action_idx not in action_topic_updates:
                    action_topic_updates[action_idx] = {}

                if not parent_author_id:
                    continue

                topic_ids = server_reads.get_post_topics(
                    self.server, target_post, client_id=self.client_id
                )
                if not topic_ids:
                    continue

                for topic_id in topic_ids:
                    topic_name = server_reads.get_topic_name_from_id(
                        self.server, topic_id, client_id=self.client_id
                    )
                    if not topic_name:
                        continue

                    agent_opinion = ray.get(
                        self.server.get_latest_agent_opinion.remote(
                            agent_id, topic_id, client_id=self.client_id
                        )
                    )
                    author_opinion = ray.get(
                        self.server.get_latest_agent_opinion.remote(
                            parent_author_id, topic_id, client_id=self.client_id
                        )
                    )

                    # Preserve existing behavior: skip if author has no opinion.
                    if author_opinion is None:
                        continue

                    # Cold-start handling mirrors llm_evaluation() without needing an LLM call.
                    if agent_opinion is None:
                        if cold_start == "inherited":
                            action_topic_updates[action_idx][topic_id] = author_opinion
                        else:
                            action_topic_updates[action_idx][topic_id] = 0.5
                        continue

                    agent_label = get_opinion_group(agent_opinion, opinion_groups)
                    author_label = get_opinion_group(author_opinion, opinion_groups)

                    peers_opinions = None
                    if evaluation_scope == "neighbors":
                        neighbor_values = ray.get(
                            self.server.get_neighbors_opinions.remote(
                                agent_id, topic_id, client_id=self.client_id
                            )
                        )
                        if neighbor_values:
                            neighbor_labels = [
                                get_opinion_group(val, opinion_groups) for val in neighbor_values
                            ]
                            peers_opinions = list(Counter(neighbor_labels).items())

                    batch_requests.append(
                        {
                            "agent_opinion": agent_label,
                            "author_opinion": author_label,
                            "post_text": post_content,
                            "topic": topic_name,
                            "peers_opinions": (
                                peers_opinions if evaluation_scope != "interlocutor_only" else None
                            ),
                        }
                    )
                    request_mappings.append(
                        {
                            "action_idx": action_idx,
                            "topic_id": topic_id,
                            "agent_opinion_value": agent_opinion,
                            "agent_opinion_label": agent_label,
                            "author_opinion_label": author_label,
                        }
                    )

            # No batchable LLM opinion requests found; apply deterministic updates only.
            if not batch_requests:
                for action_idx, topic_updates in action_topic_updates.items():
                    if action_idx < len(actions):
                        actions[action_idx].updated_opinions = topic_updates or None
                return

            self.logger.info(
                f"Batch evaluating {len(batch_requests)} LLM opinion interactions with vLLM"
            )
            responses = self._resolve_vllm_request_batches(
                batch_requests=batch_requests,
                batch_call_fn=lambda chunk: self._get_llm_actor().evaluate_opinion_batch.remote(
                    chunk
                ),
                single_call_fn=None,
                error_message="vLLM batch opinion evaluation",
                timeout_seconds=LLM_BATCH_TIMEOUT_SECONDS,
                max_chunk_size=self._annotation_chunk_size(),
            )

            for i, response in enumerate(responses):
                mapping = request_mappings[i]
                action_idx = mapping["action_idx"]
                topic_id = mapping["topic_id"]
                x_value = mapping["agent_opinion_value"]
                x_label = mapping["agent_opinion_label"]
                y_label = mapping["author_opinion_label"]

                decision = (response or "").upper()
                new_value = x_value
                if protocol_tokens.has_token(decision, protocol_tokens.AGREE):
                    _, new_value = shift_class(x_label, y_label, Direction.AGREE, opinion_groups)
                elif protocol_tokens.has_token(decision, protocol_tokens.DISAGREE):
                    _, new_value = shift_class(x_label, y_label, Direction.DISAGREE, opinion_groups)

                action_topic_updates[action_idx][topic_id] = new_value

            for action_idx, topic_updates in action_topic_updates.items():
                if action_idx < len(actions):
                    actions[action_idx].updated_opinions = topic_updates or None

        except Exception as e:
            self.logger.error(f"Failed to batch evaluate opinions: {e}")
            self._apply_standard_opinion_updates(
                opinion_requests, actions, calculate_opinion_updates_fn
            )

    def _apply_standard_opinion_updates(
        self,
        opinion_requests: List[Dict],
        actions: List[ActionDTO],
        calculate_opinion_updates_fn,
    ) -> None:
        """Apply existing per-request opinion update behavior."""
        self.logger.info(
            f"Calculating opinions for {len(opinion_requests)} interactions (standard path)"
        )
        for req in opinion_requests:
            agent_id = req["agent_id"]
            target_post = req["target_post"]
            post_data = req["post_data"]
            action_idx = req["action_index"]

            updated_opinions = calculate_opinion_updates_fn(agent_id, target_post, post_data)
            if action_idx < len(actions):
                actions[action_idx].updated_opinions = updated_opinions
