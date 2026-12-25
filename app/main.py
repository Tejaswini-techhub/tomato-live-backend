import hashlib, hmac, json, time, uuid, asyncio
from datetime import datetime, timezone, timedelta
from fastapi import FastAPI, Depends, HTTPException, Header, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import select, func
from redis import Redis
from app.config import settings
from app.database import Base, engine, get_db
from app.models import User, Order, Idempotency, RiderLocation, Offer, PaymentEvent, TrackEvent
from app.schemas import OrderCreate, StatusUpdate, LocationPing, ActorCreate, SupportAsk
from app.security import current_user, require, hash_password, create_token
from app.services import event, utcnow, dispatch_order, lookup_order_tool
from app.worker import dispatch_order_task, expire_offer_task

Base.metadata.create_all(bind=engine)
app=FastAPI(title="Tomato Live API", version="1.0.0", description="Food order dispatch and live tracking backend")
try: redis=Redis.from_url(settings.redis_url, decode_responses=True); redis.ping()
except Exception: redis=None

@app.exception_handler(HTTPException)
async def http_error(request, exc):
    from fastapi.responses import JSONResponse
    detail=exc.detail if isinstance(exc.detail,dict) else {"code":"HTTP_ERROR","message":str(exc.detail)}
    return JSONResponse(status_code=exc.status_code,content={"error":detail})

@app.get("/health")
def health(): return {"status":"ok"}

@app.post("/api/auth/register")
def register(payload: dict, db: Session=Depends(get_db)):
    role=payload.get("role")
    if role not in ["customer","restaurant","rider"]: raise HTTPException(400,detail={"code":"INVALID_ROLE","message":"Role must be customer, restaurant or rider"})
    if not payload.get("password") or len(payload["password"])<8: raise HTTPException(400,detail={"code":"WEAK_PASSWORD","message":"Password must be at least 8 characters"})
    user=User(id=str(uuid.uuid4()),role=role,name=payload.get("name","User"),password_hash=hash_password(payload["password"]),capacity=int(payload.get("capacity",2)) if role=="rider" else 0)
    db.add(user); db.commit(); return {"id":user.id,"token":create_token(user),"role":user.role}

@app.post("/api/auth/login")
def login(payload: dict, db: Session=Depends(get_db)):
    from app.security import verify_password
    user=db.execute(select(User).where(User.id==payload.get("id"))).scalar_one_or_none()
    if not user or not verify_password(payload.get("password",""),user.password_hash): raise HTTPException(401,detail={"code":"BAD_CREDENTIALS","message":"Invalid credentials"})
    return {"token":create_token(user),"id":user.id,"role":user.role}

@app.post("/api/orders")
def create_order(payload: OrderCreate, request: Request, db: Session=Depends(get_db), user: User=Depends(require("customer"))):
    key=request.headers.get("Idempotency-Key")
    if not key: raise HTTPException(400,detail={"code":"IDEMPOTENCY_KEY_REQUIRED","message":"Idempotency-Key header is required"})
    prior=db.get(Idempotency,key)
    if prior:
        order=db.get(Order,prior.order_id)
        return {"id":order.id,"status":order.status,"total":order.total}
    restaurant=db.get(User,payload.restaurant_id)
    if not restaurant or restaurant.role!="restaurant": raise HTTPException(404,detail={"code":"RESTAURANT_NOT_FOUND","message":"Restaurant not found"})
    order=Order(id=str(uuid.uuid4()),customer_id=user.id,restaurant_id=restaurant.id,status="PLACED",total=payload.total,payment_status="PENDING")
    db.add(order); db.flush(); db.add(Idempotency(key=key,order_id=order.id)); db.commit()
    return {"id":order.id,"status":order.status,"total":order.total}

@app.post("/api/orders/{order_id}/status")
def update_status(order_id: str, payload: StatusUpdate, db: Session=Depends(get_db), user: User=Depends(current_user)):
    order=db.execute(select(Order).where(Order.id==order_id).with_for_update()).scalar_one_or_none()
    if not order: raise HTTPException(404,detail={"code":"ORDER_NOT_FOUND","message":"Order not found"})
    if user.role=="customer" and order.customer_id!=user.id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Not your order"})
    if user.role=="restaurant" and order.restaurant_id!=user.id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Not your restaurant order"})
    if user.role=="rider" and order.rider_id!=user.id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Not assigned to you"})
    allowed={"PLACED":["ACCEPTED","CANCELLED"],"ACCEPTED":["READY","CANCELLED"],"READY":["PICKED_UP","CANCELLED"],"PICKED_UP":["DELIVERED"],"DELIVERED":[],"CANCELLED":[]}
    nxt=payload.status
    if nxt not in allowed.get(order.status,[]): raise HTTPException(409,detail={"code":"ILLEGAL_TRANSITION","message":f"Cannot move {order.status} to {nxt}"})
    if nxt=="ACCEPTED" and order.payment_status!="SUCCEEDED": raise HTTPException(409,detail={"code":"PAYMENT_REQUIRED","message":"Order can only be accepted after successful payment"})
    if user.role=="customer" and nxt!="CANCELLED": raise HTTPException(403,detail={"code":"ROLE_TRANSITION","message":"Customer can only cancel an eligible order"})
    if user.role=="restaurant" and nxt not in ["ACCEPTED","READY","CANCELLED"]: raise HTTPException(403,detail={"code":"ROLE_TRANSITION","message":"Restaurant cannot perform this transition"})
    if user.role=="rider" and nxt not in ["PICKED_UP","DELIVERED"]: raise HTTPException(403,detail={"code":"ROLE_TRANSITION","message":"Rider cannot perform this transition"})
    order.status=nxt; order.updated_at=utcnow(); event(db,order.id,"status",{"status":nxt}); db.commit()
    if nxt=="READY":
        try: dispatch_order_task.delay(order.id)
        except Exception: raise HTTPException(503,detail={"code":"QUEUE_UNAVAILABLE","message":"Dispatch queue unavailable; retry status update"})
    return {"id":order.id,"status":order.status,"total":order.total}

@app.post("/api/restaurants/{restaurant_id}/location")
def restaurant_location(restaurant_id: str, payload: LocationPing, db: Session=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="restaurant" or user.id!=restaurant_id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Restaurant token required"})
    loc=db.get(RiderLocation,restaurant_id)
    if not loc: loc=RiderLocation(rider_id=restaurant_id,lat=payload.lat,lng=payload.lng); db.add(loc)
    else: loc.lat=payload.lat; loc.lng=payload.lng; loc.updated_at=utcnow()
    db.commit()
    return {"restaurant_id":restaurant_id,"received":True}

@app.post("/api/riders/{rider_id}/location")
def rider_location(rider_id: str, payload: LocationPing, db: Session=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="rider" or user.id!=rider_id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Rider token required"})
    loc=db.get(RiderLocation,rider_id)
    if not loc: loc=RiderLocation(rider_id=rider_id,lat=payload.lat,lng=payload.lng); db.add(loc)
    else: loc.lat=payload.lat; loc.lng=payload.lng; loc.updated_at=utcnow()
    db.commit()
    if redis:
        redis.geoadd("riders:geo",{rider_id:(payload.lng,payload.lat)})
        redis.setex(f"rider:heartbeat:{rider_id}",settings.location_ttl_seconds,"1")
    return {"rider_id":rider_id,"received":True,"timestamp":utcnow().isoformat()}

@app.get("/api/riders/{rider_id}/offers")
def rider_offers(rider_id: str, db: Session=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="rider" or user.id!=rider_id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Rider token required"})
    offers=db.execute(select(Offer).where(Offer.rider_id==rider_id,Offer.status=="PENDING",Offer.expires_at>utcnow())).scalars().all()
    return {"offers":[{"offer_id":o.id,"order_id":o.order_id} for o in offers]}

@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
def accept_offer(rider_id: str, offer_id: str, db: Session=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="rider" or user.id!=rider_id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Rider token required"})
    offer=db.execute(select(Offer).where(Offer.id==offer_id).with_for_update()).scalar_one_or_none()
    if not offer or offer.rider_id!=rider_id: raise HTTPException(404,detail={"code":"OFFER_NOT_FOUND","message":"Offer not found"})
    if offer.status!="PENDING" or offer.expires_at<=utcnow(): raise HTTPException(409,detail={"code":"OFFER_EXPIRED","message":"Offer is no longer valid"})
    order=db.execute(select(Order).where(Order.id==offer.order_id).with_for_update()).scalar_one()
    if order.status!="READY" or order.rider_id: raise HTTPException(409,detail={"code":"ORDER_ALREADY_ASSIGNED","message":"Order is no longer available"})
    rider=db.execute(select(User).where(User.id==rider_id).with_for_update()).scalar_one()
    load=db.execute(select(func.count(Order.id)).where(Order.rider_id==rider_id,Order.status.in_(["ACCEPTED","READY","PICKED_UP"]))).scalar() or 0
    if load>=rider.capacity: raise HTTPException(409,detail={"code":"CAPACITY_FULL","message":"Rider capacity reached"})
    order.rider_id=rider_id; offer.status="ACCEPTED"
    db.execute(select(Offer).where(Offer.order_id==order.id,Offer.id!=offer.id).with_for_update())
    for other in db.execute(select(Offer).where(Offer.order_id==order.id,Offer.id!=offer.id)).scalars(): other.status="CANCELLED"
    event(db,order.id,"rider_assigned",{"rider_id":rider_id}); db.commit()
    return {"accepted":True,"order_id":order.id,"rider_id":rider_id}

@app.get("/api/orders/{order_id}")
def get_order(order_id: str, db: Session=Depends(get_db), user: User=Depends(current_user)):
    order=db.get(Order,order_id)
    if not order: raise HTTPException(404,detail={"code":"ORDER_NOT_FOUND","message":"Order not found"})
    if user.role=="customer" and order.customer_id!=user.id: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"Not your order"})
    return {"id":order.id,"status":order.status,"total":order.total,"rider_id":order.rider_id,"payment_status":order.payment_status}

@app.get("/api/orders/{order_id}/track")
async def track_order(order_id: str, request: Request, db: Session=Depends(get_db), user: User=Depends(current_user)):
    order=db.get(Order,order_id)
    if not order: raise HTTPException(404,detail={"code":"ORDER_NOT_FOUND","message":"Order not found"})
    authorized = ((user.role=="customer" and order.customer_id==user.id) or
                  (user.role=="restaurant" and order.restaurant_id==user.id) or
                  (user.role=="rider" and order.rider_id==user.id) or user.role=="admin")
    if not authorized: raise HTTPException(403,detail={"code":"FORBIDDEN","message":"You cannot track this order"})
    async def stream():
        last=0
        while not await request.is_disconnected():
            from app.database import SessionLocal
            s=SessionLocal()
            try:
                o=s.get(Order,order_id)
                if not o: break
                payload={"order_id":o.id,"status":o.status,"rider_id":o.rider_id,"eta_minutes":None}
                if o.rider_id:
                    loc=s.get(RiderLocation,o.rider_id)
                    if loc:
                        payload["rider_location"]={"lat":loc.lat,"lng":loc.lng}
                        payload["eta_minutes"]=max(1,round(distance_estimate(loc.lat,loc.lng,o.restaurant_id,s)/25*60))
                rows=s.execute(select(TrackEvent).where(TrackEvent.order_id==order_id,TrackEvent.id>last).order_by(TrackEvent.id)).scalars().all()
                for row in rows:
                    last=row.id
                    yield f"id: {row.id}\nevent: {row.event_type}\ndata: {row.payload}\n\n"
                yield f"event: tracking\ndata: {json.dumps(payload)}\n\n"
            finally: s.close()
            await asyncio.sleep(2)
    return StreamingResponse(stream(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})
def distance_estimate(lat,lng,restaurant_id,db):
    # Straight-line distance estimate; multiply by road factor in production.
    from app.services import distance_km
    destination=db.get(RiderLocation,restaurant_id)
    if not destination: return 2.0
    return distance_km(lat,lng,destination.lat,destination.lng)*1.3

@app.post("/api/payments/webhook")
async def payment_webhook(request: Request, x_signature: str=Header(default=""), db: Session=Depends(get_db)):
    raw=await request.body()
    try:
        parts=dict(item.split("=",1) for item in x_signature.split(","))
        ts=int(parts["t"]); supplied=parts["v1"]
    except Exception: raise HTTPException(400,detail={"code":"BAD_SIGNATURE_FORMAT","message":"Invalid X-Signature"})
    if abs(int(time.time())-ts)>300: raise HTTPException(401,detail={"code":"STALE_SIGNATURE","message":"Webhook timestamp outside tolerance"})
    expected=hmac.new(settings.webhook_secret.encode(),str(ts).encode()+b"."+raw,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,supplied): raise HTTPException(401,detail={"code":"INVALID_SIGNATURE","message":"Signature verification failed"})
    try: body=json.loads(raw); event_id=body["id"]; typ=body["type"]; order_id=body["data"]["order_id"]; amount=float(body["data"]["amount"])
    except Exception: raise HTTPException(400,detail={"code":"INVALID_WEBHOOK","message":"Invalid webhook payload"})
    if db.get(PaymentEvent,event_id): return {"received":True,"duplicate":True}
    if typ!="payment.succeeded": return {"received":True,"ignored":True}
    order=db.execute(select(Order).where(Order.id==order_id).with_for_update()).scalar_one_or_none()
    if not order: raise HTTPException(404,detail={"code":"ORDER_NOT_FOUND","message":"Order not found"})
    if abs(order.total-amount)>0.001: raise HTTPException(400,detail={"code":"AMOUNT_MISMATCH","message":"Payment amount does not match order"})
    order.payment_status="SUCCEEDED"; db.add(PaymentEvent(id=event_id,order_id=order_id)); event(db,order_id,"payment_succeeded",{"event_id":event_id}); db.commit()
    return {"received":True,"processed":True}

@app.post("/api/eval/actors")
def eval_actors(payload: ActorCreate, db: Session=Depends(get_db)):
    if not settings.enable_eval_actors: raise HTTPException(404,detail={"code":"NOT_FOUND","message":"Eval hooks disabled"})
    def create(role,capacity=0):
        u=User(id=str(uuid.uuid4()),role=role,name=f"Eval {role}",password_hash=hash_password(uuid.uuid4().hex),capacity=capacity)
        db.add(u); return u
    riders=[create("rider",payload.rider_capacity) for _ in range(payload.riders)]
    restaurants=[create("restaurant") for _ in range(payload.restaurants)]
    customers=[create("customer") for _ in range(payload.customers)]
    db.commit()
    # seed restaurant and rider starting coordinates for the evaluator's near point
    for u in riders+restaurants:
        db.add(RiderLocation(rider_id=u.id,lat=float(payload.near["lat"]),lng=float(payload.near["lng"])))
    db.commit()
    for u in riders+restaurants+customers: db.refresh(u)
    return {"riders":[{"id":u.id,"token":create_token(u),"capacity":u.capacity} for u in riders],"restaurants":[{"id":u.id,"token":create_token(u)} for u in restaurants],"customers":[{"id":u.id,"token":create_token(u)} for u in customers]}

@app.post("/api/support/ask")
def support_ask(payload: SupportAsk, db: Session=Depends(get_db), user: User=Depends(current_user)):
    # Tool call: retrieve authoritative order data before composing a response.
    order=lookup_order_tool(db, user.id, payload.order_id) if user.role=="customer" else (db.get(Order,payload.order_id) if payload.order_id else None)
    if not order:
        return {"answer":"I could not find an order associated with your account. Please check the order ID.","source":"order_lookup"}
    delay_reason="No delay is currently indicated by the order record."
    if order.status=="PLACED" and order.payment_status!="SUCCEEDED": delay_reason="Payment is still pending."
    elif order.status in ["ACCEPTED","READY"] and not order.rider_id: delay_reason="A rider has not yet accepted the delivery offer."
    elif order.status=="PICKED_UP": delay_reason="The order is on the way; the current system does not have live road-traffic data."
    q=payload.question.lower()
    answer=f"Your order is currently {order.status}. "
    if "late" in q or "why" in q: answer+=delay_reason
    else: answer+=f"Your order total is {order.total:.2f}. "
    return {"answer":answer,"order":{"id":order.id,"status":order.status,"total":order.total,"rider_id":order.rider_id},"delay_reason":delay_reason,"source":"order_lookup_tool"}

