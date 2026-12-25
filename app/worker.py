from celery import Celery
from app.config import settings
celery_app = Celery("tomato", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(task_serializer="json", accept_content=["json"], result_serializer="json", timezone="UTC", enable_utc=True)
@celery_app.task(name="dispatch_order")
def dispatch_order_task(order_id):
    from app.services import dispatch_order
    dispatch_order(order_id)
@celery_app.task(name="expire_offer")
def expire_offer_task(offer_id):
    from app.services import expire_and_redispatch
    expire_and_redispatch(offer_id)
