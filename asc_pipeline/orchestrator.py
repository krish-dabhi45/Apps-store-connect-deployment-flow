"""Pipeline orchestration as small, injectable async stages, so the whole flow
is testable offline with a fake LLM client and a mock Apple transport. `__main__`
is a thin CLI over these.

Flow:  input.json -> validate -> manufacture -> shape -> deploy phases
        -> (stop at manual submit gate) -> submit -> poll appVersionState
"""

from __future__ import annotations

import uuid

from .config import Config
from .execution.asc_client import AscClient
from .execution.auth.jwt_token import JWTConfig, TokenProvider
from .execution.jobs import Job, JobStore, Status
from .execution.phase_runner import Handler, Phase
from .execution.phase_runner import run as run_phases
from .execution.plan import to_deploy_plan
from .execution.poller import poll_until_ready
from .generation.graph import LLMClient, run_manufacture
from .generation.llm.nvidia_client import NvidiaClient
from .generation.llm.pool import KeyPool
from .halt import PipelineHalt
from .input_validator import to_concept
from .raw_input import PipelineInput


def build_llm_client(cfg: Config) -> NvidiaClient:
    pool = KeyPool(
        cfg.nvidia_keys_plain(), rpm=cfg.nvidia_rpm, max_inflight=cfg.nvidia_max_inflight,
        cooldown_default=cfg.nvidia_cooldown_seconds, max_wait=cfg.nvidia_max_wait_seconds,
        breaker_threshold=cfg.nvidia_breaker_threshold,
    )
    return NvidiaClient(pool, cfg.nvidia_base_url, cfg.nvidia_model,
                        temperature=cfg.llm_temperature_content,
                        request_timeout=cfg.llm_request_timeout,
                        max_tokens=cfg.llm_max_tokens,
                        retry_backoff_seconds=cfg.llm_retry_backoff_seconds,
                        retry_backoff_cap_seconds=cfg.llm_retry_backoff_cap_seconds)


def build_asc_client(cfg: Config) -> AscClient:
    tp = TokenProvider(JWTConfig.from_p8_file(
        cfg.asc_key_id, cfg.asc_issuer_id.get_secret_value(), cfg.asc_p8_path,
        duration=cfg.asc_token_duration))
    return AscClient(tp, base_url=cfg.asc_base_url,
                     max_concurrency=cfg.asc_max_concurrency,
                     max_retries=cfg.asc_max_retries,
                     backoff_cap_seconds=cfg.asc_backoff_cap_seconds,
                     server_error_delay=cfg.asc_server_error_delay)


async def manufacture_stage(client: LLMClient, pi: PipelineInput, max_attempts: int,
                            privacy_temperature: float = 0.0) -> dict:
    # Copyright formatting lives in generation/field_normalizer.py, inside the graph —
    # doing it here as well meant the same field was built twice, two ways.
    concept = to_concept(pi)
    out = await run_manufacture(client, concept, max_attempts=max_attempts,
                                privacy_temperature=privacy_temperature)
    if out["submission"] is None:
        raise PipelineHalt("manufacture", [f"{f.field}: {f.message}" for f in out["findings"]])
    return out["submission"]


def shape_stage(submission: dict, pi: PipelineInput) -> dict:
    return to_deploy_plan(
        submission,
        primary_category=pi.app.primary_category,
        content_rights=pi.legal.content_rights_declaration,
        uses_non_exempt_encryption=pi.legal.uses_non_exempt_encryption,
        manual_submit=pi.deploy.manual_submit,
        skip_session=pi.deploy.skip_session,
        platform=pi.app.platform,
    )


async def deploy_stage(
    plan: dict,
    bundle_id: str,
    store: JobStore,
    handlers: dict[Phase, Handler],
    max_attempts_per_phase: int,
    job_id: str | None = None,
) -> Job:
    job_id = job_id or f"job-{uuid.uuid4().hex[:12]}"
    store.create(job_id, {"plan": plan, "bundle_id": bundle_id})
    return await run_phases(job_id, store, handlers, max_attempts_per_phase)


async def submit_stage(client, job: Job, *, wait: bool, interval: float, timeout: float):
    p = job.payload
    app_id, version_id = p.get("app_id"), p.get("version_id")
    if not (app_id and version_id):
        raise PipelineHalt("submit", ["deploy did not record app_id/version_id — run deploy first"])
    submission_id = await client.create_review_submission(app_id, p["plan"]["platform"], version_id)
    state = await poll_until_ready(client, version_id, interval, timeout) if wait else None
    return submission_id, state


def job_succeeded(job: Job) -> bool:
    return job.status is Status.DONE
