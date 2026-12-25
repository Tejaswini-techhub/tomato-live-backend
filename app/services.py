import json, math, uuid
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from fastapi import HTTPException
from app.models import User, Order, Offer, RiderLocation, TrackEvent
from app.config import settings

def utcnow(): return datetime.now(timezone.utc)
def distance_km(a,b,c,d):
    r=6371
    p1,p2=math.radians(a),math.radians(c)
    dp=math.radians(c-a); dl=math.radians(d-b)
    x=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 2*r*math.asin(math.sqrt(x))

def event(db, order_id, typ, payload):
    db.add(TrackEvent(order_id=order_id,event_type=typ,payload=json.dumps(payload)))

def dispatch_order(order_id: str):
    from app.database import SessionLocal
    db=SessionLocal()
    try:
        order=db.execute(select(Order).where(Order.id==order_id).with_for_update()).scalar_one_or_none()
        if not order or order.status!="READY" or order.rider_id: return
        active_offers=db.execute(select(Offer).where(Offer.order_id==order_id,Offer.status=="PENDING",Offer.expires_at>utcnow())).scalars().all()
        if active_offers: return
        used=db.execute(select(func.count(Order.id)).where(Order.rider_id.is_not(None),Order.status.in_(["ACCEPTED","READY","PICKED_UP"]))).all()
        locations=db.execute(select(RiderLocation)).scalars().all()
        # Do not send a second offer to a rider who already declined or timed out.
        previously_offered=set(db.execute(
            select(Offer.rider_id).where(Offer.order_id==order_id)
        ).scalars().all())
        candidates=[]
        for loc in locations:
            if loc.rider_id in previously_offered: continue
            rider=db.get(User,loc.rider_id)
            if not rider or rider.role!="rider" or not rider.active: continue
            if (utcnow()-loc.updated_at.replace(tzinfo=timezone.utc) if loc.updated_at.tzinfo is None else utcnow()-loc.updated_at).total_seconds()>settings.location_ttl_seconds: continue
            load=db.execute(select(func.count(Order.id)).where(Order.rider_id==rider.id,Order.status.in_(["ACCEPTED","READY","PICKED_UP"]))).scalar() or 0
            if load>=rider.capacity: continue
            # Restaurant location is represented by its most recent location ping in this MVP.
            restloc=db.get(RiderLocation, order.restaurant_id)
            if not restloc: continue
            dist=distance_km(restloc.lat,restloc.lng,loc.lat,loc.lng)
            if dist<=settings.dispatch_radius_km: candidates.append((dist,rider.id))
        if not candidates: return
        candidates.sort()
        rider_id=candidates[0][1]
        offer=Offer(id=str(uuid.uuid4()),order_id=order_id,rider_id=rider_id,status="PENDING",expires_at=utcnow()+timedelta(seconds=settings.offer_timeout_seconds))
        db.add(offer); event(db,order_id,"offer_created",{"offer_id":offer.id,"rider_id":rider_id})
        db.commit()
        # Schedule automatic expiry; the next candidate is dispatched after timeout.
        from app.worker import expire_offer_task
        expire_offer_task.apply_async(args=[offer.id], countdown=settings.offer_timeout_seconds)
        # Schedule timeout handling outside the HTTP request.
        from app.worker import expire_offer_task
        expire_offer_task.apply_async(args=[offer.id], countdown=settings.offer_timeout_seconds)
    except Exception:
        db.rollback(); raise
    finally: db.close()

def expire_and_redispatch(offer_id: str):
    from app.database import SessionLocal
    db=SessionLocal()
    try:
        offer=db.get(Offer,offer_id)
        if not offer or offer.status!="PENDING": return
        if offer.expires_at>utcnow(): return
        offer.status="EXPIRED"
        order_id=offer.order_id
        db.commit()
    finally: db.close()
    dispatch_order(order_id)


def lookup_order_tool(db, customer_id: str, order_id: str | None = None):
    """Grounding tool used by support: returns only persisted order facts."""
    if order_id:
        order=db.get(Order, order_id)
        if order and order.customer_id != customer_id:
            return None
        return order
    return db.execute(select(Order).where(Order.customer_id==customer_id).order_by(Order.created_at.desc())).scalars().first()
