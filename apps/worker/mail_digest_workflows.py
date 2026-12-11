"""The workflows of the digest and of the record of shadow mode (SPEC 5.2, ADR 0001).
Each is how the gateway asks a space's worker for one thing to show the owner."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from apps.worker.mail_digest_messages import (
    DIGEST_WORKFLOW,
    MAKE_DIGEST,
    SHADOW_RECORD,
    SHADOW_WORKFLOW,
    DigestRequest,
    MailDigest,
    ShadowRecord,
    ShadowRequest,
)

# Both read the database and ask no provider.
READ_TIMEOUT = timedelta(seconds=15)


@workflow.defn(name=DIGEST_WORKFLOW)
class MailDigestWorkflow:
    @workflow.run
    async def run(self, request: DigestRequest) -> MailDigest:
        return await workflow.execute_activity(
            MAKE_DIGEST,
            request,
            result_type=MailDigest,
            start_to_close_timeout=READ_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn(name=SHADOW_WORKFLOW)
class MailShadowRecordWorkflow:
    @workflow.run
    async def run(self, request: ShadowRequest) -> ShadowRecord:
        return await workflow.execute_activity(
            SHADOW_RECORD,
            request,
            result_type=ShadowRecord,
            start_to_close_timeout=READ_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
