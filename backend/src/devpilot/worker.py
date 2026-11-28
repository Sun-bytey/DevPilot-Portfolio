from celery import Celery

from devpilot.config import get_settings

app = Celery(
    "devpilot", broker=get_settings().redis_url.get_secret_value(), include=["devpilot.jobs.tasks"]
)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_soft_time_limit=300,
    task_time_limit=360,
    task_default_queue="agent",
    task_routes={
        "devpilot.index_document": {"queue": "index"},
        "devpilot.rag_run": {"queue": "agent"},
    },
    broker_connection_timeout=5,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        "visibility_timeout": 900,
        "socket_connect_timeout": 5,
        "socket_timeout": 5,
        "global_keyprefix": get_settings().job_queue_prefix,
    },
)
