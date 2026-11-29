"""Serve-owned annotation cutover and explicit legacy rollback. [daveey]"""
from contextlib import asynccontextmanager
import os
import sys
from hermes_cli.fact_annotation_custody import joined_to_thread


@asynccontextmanager
async def lifespan(app):
    from hermes_cli import fact_annotation_boot
    if getattr(app.state, 'annotation_facts', None) is not None:
        raise RuntimeError('annotation startup custody retained')
    # Opt in until asynchronous activation can guarantee non-blocking serve.
    # health: allow HX002 -- creator-defined rollback switch, never a credential
    enabled = os.environ.get('HERMES_FACTS_ANNOTATION', '0').strip().lower() not in ('0', 'off', 'false', 'no')
    from hermes_cli import startup_observations
    eligible = enabled and sys.platform.startswith('linux')
    startup_observations.decision('annotation', enabled, eligible)
    if not eligible:
        yield
        return
    def retain(runtime):
        app.state.annotation_facts = runtime
    try:
        await joined_to_thread(fact_annotation_boot.prepare, on_created=retain)
        yield
    finally:
        runtime = getattr(app.state, 'annotation_facts', None)
        if runtime is not None:
            await joined_to_thread(runtime.close, after_success=lambda:
                                   setattr(app.state, 'annotation_facts', None))
