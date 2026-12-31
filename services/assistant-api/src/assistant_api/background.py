"""Standalone Assistant scheduler/worker for generic follow-ups and provider jobs.

Run python -m assistant_api.background scheduler|worker [--once]. Uses the same
.env and SQLite as the API; apply scripts.migrate_sqlite upgrade first.
"""
import argparse
import asyncio
import os
import signal
from datetime import UTC, datetime
from assistant_api.main import create_app
from assistant_api.core.config import get_settings
from assistant_api.core.observability import emit_event
from assistant_api.services import follow_ups
from assistant_api.commute.heartbeat import record_heartbeat


async def tick(app, component, identity, *, now=None, active_state=None):
    """Process captured text, queued memory, supplements, follow-ups and provider work in the shared worker."""
    from assistant_api.commute.scheduler import scheduler_tick as provider_scheduler
    from assistant_api.commute.worker import worker_tick as provider_worker
    now=now or datetime.now(UTC)
    runtime=app.state.commute_runtime
    settings=app.state.settings
    async with app.state.session_factory() as db:
        await record_heartbeat(db,component=component,instance_id=identity,now=now)
    if component=='scheduler':
        from assistant_api.services.commute_lifecycle import materialize_follow_up_rules
        await materialize_follow_up_rules(app,now=now)
        from assistant_api.services.conversation_batches import schedule as schedule_conversation_batches
        await schedule_conversation_batches(app,now=now)
        count=await follow_ups.scheduler_tick(app,now=now,scheduler_id=identity)
        # Weather/provider refreshes do not plan user actions or start another AI planner.
        async with app.state.session_factory() as db:
            await provider_scheduler(db,settings,owner=identity,now=now,auto_analysis_mode='weather_only',enqueue_enabled=settings.commute_auto_weather_enabled,runtime=None,staged_notifications=True)
        return count
    from assistant_api.services import capture_intake, supplements
    from assistant_api.services import memory_repository
    memory_handled=await memory_repository.process_pending(app)
    handled=await supplements.worker_tick(app,worker_id=identity) or bool(memory_handled)
    # Retain follow-up progress even when supplement submissions are arriving continuously.
    handled=await follow_ups.worker_tick(app,now=now,worker_id=identity) or handled
    async with app.state.session_factory() as db:
        provider_handled=await provider_worker(db,runtime,worker_id=identity,now=now,active_state=active_state)
    handled=any(provider_handled) or handled
    captured=await capture_intake.worker_tick(app)
    return handled or captured


async def run(component, *, once=False):
    """Own one application lifespan and process the selected persisted queue until signalled."""
    settings=get_settings()
    app=create_app(settings)
    identity=f'assistant-{component}:{os.getpid()}'
    stop=asyncio.Event()
    loop=asyncio.get_running_loop()
    for signum in (signal.SIGTERM,signal.SIGINT):
        loop.add_signal_handler(signum,stop.set)
    async with app.router.lifespan_context(app):
        from assistant_api.commute.heartbeat import heartbeat_loop
        active_state={'job':None}
        heartbeat=asyncio.create_task(heartbeat_loop(app.state.session_factory, component=component, instance_id=identity, interval_seconds=settings.commute_heartbeat_interval_seconds, stop=stop, active_job=lambda: active_state['job'], lease_seconds=settings.commute_job_lease_seconds))
        try:
            from assistant_api.services import bark_notifications, browser_push
            notifications = (asyncio.create_task(browser_push.run_worker(app, stop))
                if component == 'worker' and app.state.settings.web_push_enabled and not once else None)
            bark_worker = (asyncio.create_task(bark_notifications.run_worker(app, stop))
                if component == 'worker' and settings.bark_web_origin and not once else None)
            from assistant_api.services import conversation_batches
            analyzer = getattr(app.state, 'conversation_memory_executor', None)
            conversation_worker = (asyncio.create_task(conversation_batches.worker_loop(app, identity, stop))
                if component == 'worker' and analyzer is not None and not once else None)
            if component == 'worker' and once:
                if analyzer is not None:
                    await conversation_batches.process_one(app, identity)
                await browser_push.tick(app)
                await bark_notifications.tick(app)
            try:
                await process_loop(app,component,identity,stop,once,active_state)
            finally:
                stop.set()
                if conversation_worker:
                    await conversation_worker
                if notifications:
                    await notifications
                if bark_worker:
                    await bark_worker
        finally:
            stop.set()
            await heartbeat


async def process_loop(app,component,identity,stop,once,active_state):
    """Poll persisted queues while the independent heartbeat keeps long provider calls alive."""
    while not stop.is_set():
        try:
            await tick(app,component,identity,active_state=active_state)
        except Exception:
            emit_event('background_tick_failure',level='error',category='queue_failure',component=component)
            if once:
                raise RuntimeError("Assistant background tick failed") from None
        if once:
            return
        try:
            await asyncio.wait_for(stop.wait(),timeout=5)
        except TimeoutError:
            pass


async def resume_conversation_analysis(user_id,batch_id):
    """After credential repair, release one authorized parked batch for the ordinary worker."""
    from assistant_api.infrastructure.database import create_engine_and_factory
    from assistant_api.services.conversation_batches import resume_authorized_batch
    engine,factory=create_engine_and_factory(get_settings().database_url)
    try:
        async with factory.begin() as db:
            return await resume_authorized_batch(db,user_id,batch_id,datetime.now(UTC))
    finally:
        await engine.dispose()


def main():
    """Start an independent scheduler or worker using the API's existing configuration."""
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('component',choices=['scheduler','worker','resume-conversation-analysis'])
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--user-id')
    parser.add_argument('--batch-id')
    args=parser.parse_args()
    if args.component == 'resume-conversation-analysis':
        if not args.user_id or not args.batch_id:
            parser.error('resume-conversation-analysis requires --user-id and --batch-id')
        if not asyncio.run(resume_conversation_analysis(args.user_id,args.batch_id)):
            parser.exit(1,'No authorized paused batch matched.\n')
        return
    asyncio.run(run(args.component,once=args.once))


if __name__=='__main__':
    main()
