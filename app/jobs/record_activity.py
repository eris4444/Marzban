from app import activity, scheduler

if activity.ENABLED:
    # one reader per running core for the access log; new counts to disk every minute,
    # rows older than USER_ACTIVITY_DAYS deleted every hour
    scheduler.add_job(activity.ensure_readers, 'interval', seconds=10, coalesce=True, max_instances=1)
    scheduler.add_job(activity.flush, 'interval', seconds=60, coalesce=True, max_instances=1)
    scheduler.add_job(activity.flush, 'interval', hours=1, kwargs={"purge": True}, coalesce=True, max_instances=1)
    # reverse DNS names of new addresses (tells Instagram, WhatsApp and Facebook apart)
    scheduler.add_job(activity.resolve_names, 'interval', seconds=60, coalesce=True, max_instances=1)
