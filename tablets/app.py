"""MediStock inventory application with AWS and local development storage."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging, os, re, uuid, secrets, hashlib, hmac, threading
from functools import wraps

from flask import Flask, jsonify, render_template, request, session, redirect, url_for
try:
 from dotenv import load_dotenv
 load_dotenv()
except ImportError:
 pass
app = Flask(__name__)
secret_key=os.getenv('FLASK_SECRET_KEY')
if os.getenv('FLASK_ENV') == 'production' and not secret_key:
 raise RuntimeError('FLASK_SECRET_KEY must be set to a strong random value in production.')
app.config.update(SECRET_KEY=secret_key or 'dev-only-change-me', SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=os.getenv('FLASK_ENV') == 'production')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

now = date.today()
LOCAL_MODE = os.getenv('LOCAL_MODE', 'true').lower() == 'true' or not os.getenv('AWS_REGION')
medicines=[]
dispenses=[]
activity=[]; movements=[]
stock_lock=threading.Lock()

def status(m):
 if int(m['quantity']) <= 0: return 'Out of Stock'
 if date.fromisoformat(m['expiry']) <= now + timedelta(days=int(os.getenv('EXPIRY_WARNING_DAYS','90'))): return 'Expiring Soon'
 if int(m['quantity']) <= int(m['threshold']): return 'Low Stock'
 return 'In Stock'
def log_event(m, action, delta=0, reason=''):
 event={'id':str(uuid.uuid4()),'medicine_id':m['id'],'medicine':m['name'],'action':action,'delta':delta,'reason':reason,'who':session.get('user','Signed in user'),'at':datetime.now(timezone.utc).isoformat()}
 activity.insert(0,event); movements.insert(0,event)
def auth(f):
 @wraps(f)
 def wrapper(*a,**kw):
  if not session.get('user'):
   return jsonify(error='Public session is unavailable. Reload the page.'),401
  if session.get('role') not in ('Administrator','Staff','Public'):
   return jsonify(error='This account does not have an application role.'),403
  return f(*a,**kw)
 return wrapper

def admin_required(f):
 @wraps(f)
 @auth
 def wrapper(*a,**kw):
  if session.get('role')!='Administrator':
   return jsonify(error='Administrator access is required.'),403
  return f(*a,**kw)
 return wrapper

@app.before_request
def session_protection():
 # Anonymous visitor sessions replace the sign-in flow. Each visitor gets an
 # isolated CSRF token; inventory and inventory APIs are available publicly.
 if not session.get('user'):
  session['user']='Public User'
  session['role']='Public'
  session['_csrf']=secrets.token_urlsafe(32)
 # Recheck active staff status on every request so deactivation takes effect
 # immediately for browser pages and API calls.
 if session.get('role')=='Administrator':
  admin_email=os.getenv('ADMIN_USERNAME','').strip().lower()
  admin_hash=os.getenv('ADMIN_PASSWORD_HASH','')
  if not admin_email or session.get('username')!=admin_email or session.get('admin_auth_tag')!=hashlib.sha256(admin_hash.encode()).hexdigest():
   session.clear()
   if request.path.startswith('/api/'):
    return jsonify(error='Admin access was revoked. Sign in again.'),401
   return redirect(url_for('login'))
 if session.get('role')=='Staff' and session.get('username'):
  user=find_user(session['username'])
  admin_email=os.getenv('ADMIN_USERNAME','').strip().lower()
  if not user or not user.get('active') or user.get('provisioned_by')!=admin_email:
   session.clear()
   if request.path.startswith('/api/'):
    return jsonify(error='Your staff account is inactive. Contact an administrator.'),401
   return redirect(url_for('login'))
 if request.method in ('POST','PUT','PATCH','DELETE'):
  if request.headers.get('X-CSRFToken') != session.get('_csrf'):
   return jsonify(error='Your session token expired. Reload the page and try again.'), 400

_ddb = None
_table = None
_users_table = None
_dispense_table = None
def table():
 global _ddb, _table
 if _table is None:
  import boto3
  _ddb = boto3.resource('dynamodb', region_name=os.getenv('AWS_REGION'))
  _table = _ddb.Table(os.getenv('DYNAMODB_TABLE', 'medistock-medicines'))
 return _table
def dispense_table():
 global _ddb, _dispense_table
 if _dispense_table is None:
  import boto3
  if _ddb is None: _ddb = boto3.resource('dynamodb', region_name=os.getenv('AWS_REGION'))
  _dispense_table = _ddb.Table(os.getenv('DYNAMODB_DISPENSE_TABLE','medistock-dispenses'))
 return _dispense_table

def users_table():
 global _ddb, _users_table
 if _users_table is None:
  import boto3
  if _ddb is None: _ddb = boto3.resource('dynamodb', region_name=os.getenv('AWS_REGION'))
  _users_table = _ddb.Table(os.getenv('DYNAMODB_USERS_TABLE', 'medistock-users'))
 return _users_table
def find_user(username):
 key=username.strip().lower()
 if LOCAL_MODE: return local_users.get(key)
 return users_table().get_item(Key={'username':key}).get('Item')
def records():
 if LOCAL_MODE: return medicines
 try:
  items=table().scan().get('Items', [])
  for item in items:
   item['quantity']=int(item.get('quantity',0)); item['threshold']=int(item.get('threshold',0))
  return items
 except Exception:
  app.logger.exception('DynamoDB inventory read failed')
  raise
def save_record(m):
 low_now=int(m['quantity']) <= int(m['threshold'])
 was_alerted=bool(m.get('low_alert_active', False))
 m['low_alert_active']=low_now
 if low_now and not was_alerted and os.getenv('SNS_TOPIC_ARN') and not LOCAL_MODE:
  try:
   import boto3
   boto3.client('sns',region_name=os.getenv('AWS_REGION')).publish(
    TopicArn=os.environ['SNS_TOPIC_ARN'],
    Subject='MediStock low stock alert',
    Message=f"{m['name']} (batch {m['batch']}) is at {m['quantity']} {m['unit']}; threshold is {m['threshold']}."
   )
  except Exception: app.logger.exception('SNS low-stock notification failed')
 if not LOCAL_MODE: table().put_item(Item={k:(Decimal(str(v)) if k in ('quantity','threshold') else v) for k,v in m.items()})
def remove_record(m):
 if not LOCAL_MODE: table().delete_item(Key={'id':m['id']})
@app.get('/')
def index():
 cats=sorted({m['category'] for m in records()}); suppliers=sorted({m['supplier'] for m in records()})
 notifications=[{'text':f"{m['name']} is {status(m).lower()}",'id':m['id'],'read':False} for m in records() if status(m) in ('Low Stock','Out of Stock','Expiring Soon')]
 if not session.get('_csrf'): session['_csrf']=secrets.token_urlsafe(32)
 return render_template('index.html', local_mode=LOCAL_MODE, facility_name=os.getenv('FACILITY_NAME','Medical Center'), user=session.get('user','Guest'), role=session.get('role','Staff'), cats=cats,suppliers=suppliers, warning=int(os.getenv('EXPIRY_WARNING_DAYS','90')), csrf_token=session['_csrf'])
@app.get('/api/medicines')
@auth
def list_meds():
 items=[{**m,'status':status(m)} for m in records()]
 return jsonify(items=items)
@app.post('/api/medicines')
@auth
def create_med():
 d=request.get_json(silent=True) or {}; err=validate(d)
 if err:return jsonify(error=err),400
 m={k:d.get(k,'') for k in ['name','generic','category','batch','unit','expiry','supplier','location','notes']}; m.update(id=str(uuid.uuid4()),quantity=int(d['quantity']),threshold=int(d['threshold']),created=datetime.now(timezone.utc).isoformat())
 records().insert(0,m) if LOCAL_MODE else None; save_record(m); log_event(m,'Medicine added'); return jsonify(item={**m,'status':status(m)})
@app.put('/api/medicines/<mid>')
@auth
def update_med(mid):
 m=next((x for x in records() if x['id']==mid),None)
 if not m:return jsonify(error='Medicine not found.'),404
 d=request.get_json(silent=True) or {}; err=validate(d)
 if err:return jsonify(error=err),400
 def apply_update():
  for k in ['name','generic','category','batch','unit','expiry','supplier','location','notes']: m[k]=d.get(k,'')
  m['quantity']=int(d['quantity']);m['threshold']=int(d['threshold']);m['updated']=datetime.now(timezone.utc).isoformat();save_record(m)
 if LOCAL_MODE:
  with stock_lock: apply_update()
 else: apply_update()
 log_event(m,'Medicine details edited');return jsonify(item={**m,'status':status(m)})
@app.delete('/api/medicines/<mid>')
@auth
def delete_med(mid):
 m=next((x for x in records() if x['id']==mid),None)
 if not m:return jsonify(error='Medicine not found.'),404
 if LOCAL_MODE: records().remove(m)
 remove_record(m); log_event(m,'Medicine deleted');return jsonify(ok=True)
@app.post('/api/medicines/<mid>/stock')
@auth
def stock_update(mid):
 m=next((x for x in records() if x['id']==mid),None); d=request.get_json(silent=True) or {}
 if not m:return jsonify(error='Medicine not found.'),404
 try: qty=int(d.get('quantity',0))
 except (TypeError,ValueError):return jsonify(error='Enter a whole number quantity.'),400
 kind=d.get('kind'); reason=str(d.get('reason','')).strip()
 if qty<=0:return jsonify(error='Quantity must be greater than zero.'),400
 if kind not in ('received','dispensed','adjusted'):return jsonify(error='Choose a valid update type.'),400
 delta=qty if kind in ('received','adjusted') else -qty
 if LOCAL_MODE:
  with stock_lock:
   m=next((x for x in medicines if x['id']==mid),None)
   if not m:return jsonify(error='Medicine not found.'),404
   if int(m['quantity'])+delta<0:return jsonify(error='This would reduce stock below zero.'),400
   m['quantity']=int(m['quantity'])+delta
 else:
  if int(m['quantity'])+delta<0:return jsonify(error='This would reduce stock below zero.'),400
  m['quantity']=int(m['quantity'])+delta
 save_record(m);log_event(m,kind.title(),delta,reason);return jsonify(item={**m,'status':status(m)})
@app.get('/api/dispenses')
@auth
def list_dispenses():
 if LOCAL_MODE: items=list(dispenses)
 else:
  try: items=dispense_table().scan().get('Items',[])
  except Exception:
   app.logger.exception('Dispense history read failed')
   return jsonify(error='Dispense history is temporarily unavailable.'),503
 for item in items:
  if 'quantity' in item:item['quantity']=int(item['quantity'])
 items.sort(key=lambda x:(x.get('date',''),x.get('created_at','')),reverse=True)
 return jsonify(items=items)

@app.post('/api/dispenses')
@auth
def create_dispense():
 d=request.get_json(silent=True) or {}
 customer=str(d.get('customer_name','')).strip()
 customer_mobile=str(d.get('customer_mobile','')).strip()
 normalized_mobile=re.sub(r'[\s()-]','',customer_mobile)
 payment_method=str(d.get('payment_method','')).strip()
 medicine_id=str(d.get('medicine_id','')).strip()
 try: quantity=int(d.get('quantity',0))
 except (TypeError,ValueError): return jsonify(error='Enter a whole-number quantity.'),400
 try: dispense_date=date.fromisoformat(str(d.get('date','')))
 except (TypeError,ValueError): return jsonify(error='Choose a valid dispense date.'),400
 if not customer or len(customer)>120: return jsonify(error='Enter a customer name (up to 120 characters).'),400
 if not re.fullmatch(r'\+?\d{10,15}',normalized_mobile): return jsonify(error='Enter a valid mobile number with 10 to 15 digits.'),400
 if payment_method not in ('Cash','UPI'): return jsonify(error='Choose Cash or UPI as the payment method.'),400
 if not medicine_id: return jsonify(error='Select a medicine.'),400
 if quantity<=0: return jsonify(error='Quantity must be greater than zero.'),400
 if dispense_date>date.today(): return jsonify(error='Dispense date cannot be in the future.'),400
 request_id=str(d.get('request_id') or uuid.uuid4())
 try: request_id=str(uuid.UUID(request_id))
 except ValueError: return jsonify(error='Invalid dispense request. Please reopen the form and try again.'),400
 history={'id':request_id,'medicine_id':medicine_id,'customer_name':customer,'customer_mobile':customer_mobile,'payment_method':payment_method,'quantity':quantity,'date':dispense_date.isoformat(),'created_at':datetime.now(timezone.utc).isoformat(),'dispensed_by':session.get('user','Signed in user')}
 if LOCAL_MODE:
  with stock_lock:
   existing=next((x for x in dispenses if x['id']==request_id),None)
   if existing:
    existing_medicine=next((m for m in medicines if m['id']==medicine_id),None)
    return jsonify(item=existing,medicine=({**existing_medicine,'status':status(existing_medicine)} if existing_medicine else None)),200
   medicine=next((m for m in medicines if m['id']==medicine_id),None)
   if not medicine:return jsonify(error='Medicine not found.'),404
   if date.fromisoformat(medicine['expiry'])<date.today():return jsonify(error='This medicine has expired and cannot be dispensed.'),400
   if quantity>int(medicine['quantity']):return jsonify(error=f'Only {medicine["quantity"]} {medicine["unit"]} available.'),409
   history['medicine_name']=medicine['name']; history['unit']=medicine['unit']
   medicine['quantity']=int(medicine['quantity'])-quantity
   medicine['updated']=datetime.now(timezone.utc).isoformat()
   dispenses.insert(0,history)
 else:
  medicine=next((m for m in records() if m['id']==medicine_id),None)
  if not medicine:return jsonify(error='Medicine not found.'),404
  if date.fromisoformat(medicine['expiry'])<date.today():return jsonify(error='This medicine has expired and cannot be dispensed.'),400
  if quantity>int(medicine['quantity']):return jsonify(error=f'Only {medicine["quantity"]} {medicine["unit"]} available.'),409
  history['medicine_name']=medicine['name']; history['unit']=medicine['unit']
  try:
   import boto3
   from boto3.dynamodb.types import TypeSerializer
   serializer=TypeSerializer(); client=boto3.client('dynamodb',region_name=os.getenv('AWS_REGION'))
   av=lambda data:{k:serializer.serialize(v) for k,v in data.items()}
   client.transact_write_items(TransactItems=[
    {'Update':{'TableName':os.getenv('DYNAMODB_TABLE','medistock-medicines'),'Key':av({'id':medicine_id}),'UpdateExpression':'SET quantity = quantity - :qty, updated = :updated','ConditionExpression':'quantity >= :qty AND expiry >= :today','ExpressionAttributeValues':av({':qty':quantity,':updated':datetime.now(timezone.utc).isoformat(),':today':date.today().isoformat()})}},
    {'Put':{'TableName':os.getenv('DYNAMODB_DISPENSE_TABLE','medistock-dispenses'),'Item':av(history),'ConditionExpression':'attribute_not_exists(id)'}}
   ])
  except Exception as exc:
   code=getattr(exc,'response',{}).get('Error',{}).get('Code','')
   if code=='TransactionCanceledException':
    existing=dispense_table().get_item(Key={'id':request_id}).get('Item')
    if existing:existing['quantity']=int(existing['quantity'])
    if existing:return jsonify(item=existing,medicine={**medicine,'status':status(medicine)}),200
    latest=next((m for m in records() if m['id']==medicine_id),None)
    if latest and date.fromisoformat(latest['expiry'])<date.today():return jsonify(error='This medicine has expired and cannot be dispensed.'),400
    if latest:return jsonify(error=f'Available stock changed. Only {latest["quantity"]} {latest["unit"]} available.'),409
    return jsonify(error='Stock changed before this dispense could be saved. Refresh and try again.'),409
   app.logger.exception('Dispense transaction failed')
   return jsonify(error='Dispense could not be saved. No stock was changed.'),503
  medicine['quantity']=int(medicine['quantity'])-quantity
  medicine['updated']=history['created_at']
 log_event(medicine,'Dispensed',-quantity,customer)
 return jsonify(item=history,medicine={**medicine,'status':status(medicine)}),201

@app.get('/api/activity')
@auth
def get_activity():return jsonify(items=activity[:40],movements=movements[:100])
def verify_password(encoded, password):
 try:
  algorithm,iterations,salt,expected=encoded.split('$',3)
  actual=hashlib.pbkdf2_hmac(algorithm,password.encode(),bytes.fromhex(salt),int(iterations)).hex()
  return hmac.compare_digest(actual,expected)
 except Exception:
  app.logger.error('A password hash is malformed')
  return False

def hash_password(password):
 salt=secrets.token_bytes(16)
 digest=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,600000).hex()
 return f"sha256$600000${salt.hex()}${digest}"

@app.post('/api/session')
def sign_in():
 return jsonify(error='Sign-in is disabled; MediStock is open to public access.'),410

@app.get('/login')
def login():
 return render_template('login_demo.html')

@app.get('/admin/login')
def admin_login():
 return redirect(url_for('index'))

@app.get('/staff/login')
def staff_login():
 return redirect(url_for('index'))

@app.get('/register')
def register_disabled():
 return redirect(url_for('index'))

local_users={}
@app.get('/api/staff')
@admin_required
def list_staff():
 try:
  users=list(local_users.values()) if LOCAL_MODE else users_table().scan().get('Items',[])
  admin_email=os.getenv('ADMIN_USERNAME','').strip().lower()
  safe=[{'email':u.get('username',''),'display_name':u.get('display_name',''),'active':bool(u.get('active')),'role':'Staff','created':u.get('created','')} for u in users if u.get('role')=='Staff' and u.get('provisioned_by')==admin_email]
  safe.sort(key=lambda u:u['email'])
  return jsonify(items=safe)
 except Exception:
  app.logger.exception('Staff account list failed')
  return jsonify(error='Staff accounts are temporarily unavailable.'),503

@app.post('/api/staff')
@admin_required
def create_staff():
 d=request.get_json(silent=True) or {}
 email=str(d.get('email','')).strip().lower(); display=str(d.get('display_name','')).strip(); password=str(d.get('password',''))
 if len(email)>254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email):return jsonify(error='Enter a valid staff email address.'),400
 if email==os.getenv('ADMIN_USERNAME','').strip().lower():return jsonify(error='The Admin email cannot be used for a Staff account.'),400
 if not display or len(display)>80:return jsonify(error='Enter a staff name (up to 80 characters).'),400
 if len(password)<12:return jsonify(error='Use a password with at least 12 characters.'),400
 admin_email=os.getenv('ADMIN_USERNAME','').strip().lower()
 user={'username':email,'display_name':display,'password_hash':hash_password(password),'role':'Staff','active':True,'provisioned_by':admin_email,'created':datetime.now(timezone.utc).isoformat()}
 try:
  if LOCAL_MODE:
   if email in local_users:return jsonify(error='A staff account with that email already exists.'),409
   local_users[email]=user
  else:
   users_table().put_item(Item=user,ConditionExpression='attribute_not_exists(username)')
  return jsonify(item={'email':email,'display_name':display,'active':True,'role':'Staff'}),201
 except Exception as exc:
  if exc.__class__.__name__=='ConditionalCheckFailedException':return jsonify(error='A staff account with that email already exists.'),409
  app.logger.exception('Staff account creation failed')
  return jsonify(error='Staff account could not be created.'),503

@app.put('/api/staff/<path:email>')
@admin_required
def update_staff(email):
 email=email.strip().lower(); d=request.get_json(silent=True) or {}
 admin_email=os.getenv('ADMIN_USERNAME','').strip().lower()
 user=find_user(email)
 if not user or user.get('role')!='Staff' or user.get('provisioned_by')!=admin_email:
  return jsonify(error='Staff account not found.'),404
 display=str(d.get('display_name',user.get('display_name',''))).strip()
 if not display or len(display)>80:return jsonify(error='Enter a staff name (up to 80 characters).'),400
 active=d.get('active')
 if not isinstance(active,bool):return jsonify(error='Choose whether this staff account is active.'),400
 password=str(d.get('password',''))
 if password and len(password)<12:return jsonify(error='A new password must have at least 12 characters.'),400
 try:
  user.update(display_name=display,active=active)
  if password:user['password_hash']=hash_password(password)
  if LOCAL_MODE:local_users[email]=user
  else:
   update='SET display_name = :name, active = :active'
   values={':name':display,':active':active}
   if password:update+=', password_hash = :password';values[':password']=user['password_hash']
   users_table().update_item(Key={'username':email},UpdateExpression=update,ExpressionAttributeValues=values)
  return jsonify(item={'email':email,'display_name':display,'active':active,'role':'Staff'})
 except Exception:
  app.logger.exception('Staff account update failed')
  return jsonify(error='Staff account could not be updated.'),503

@app.post('/api/profile')
@auth
def update_profile():
 if not session.get('user'): return jsonify(error='Please sign in to continue.'),401
 d=request.get_json(silent=True) or {}; display=str(d.get('display_name','')).strip()
 if not display or len(display)>80: return jsonify(error='Enter a name up to 80 characters.'),400
 username=session.get('username','').lower(); user=find_user(username) if username else None
 try:
  if user:
   user['display_name']=display
   if LOCAL_MODE: local_users[username]=user
   else: users_table().update_item(Key={'username':username},UpdateExpression='SET display_name = :name',ExpressionAttributeValues={':name':display})
  session['user']=display
  return jsonify(ok=True,user=display)
 except Exception:
  app.logger.exception('Profile update failed'); return jsonify(error='Profile could not be updated.'),503

@app.post('/api/signout')
@auth
def sign_out():
 session.clear()
 return jsonify(ok=True)

def validate(d):
 required=['name','generic','category','batch','quantity','threshold','unit','expiry','supplier','location']
 if any(not str(d.get(k,'')).strip() for k in required):return 'Complete all required fields.'
 try:
  if int(d['quantity'])<0 or int(d['threshold'])<0:return 'Quantity and threshold cannot be negative.'
 except (ValueError,TypeError):return 'Quantity and threshold must be whole numbers.'
 try:date.fromisoformat(d['expiry'])
 except ValueError:return 'Enter a valid expiry date.'
 return None
@app.get('/health')
def health():return jsonify(status='ok',mode='local' if LOCAL_MODE else 'aws')
@app.errorhandler(404)
def not_found(e):return jsonify(error='The requested page was not found.'),404
@app.errorhandler(500)
def server_error(e):app.logger.exception('Unhandled application error');return render_template('error.html'),500
if __name__=='__main__':app.run(host='127.0.0.1',port=int(os.getenv('PORT','5000')),debug=os.getenv('FLASK_ENV')!='production')
