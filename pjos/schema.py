"""Small, deny-by-default wire schema shared by the API and read-only collector."""
import math, re, time, uuid

MAX_BODY = 32768
SERVICES = {
    'carState': {'vEgo': (0, 100), 'gearShifter': str, 'fuelGauge': (0, 1), 'doorOpen': bool,
                 'seatbeltUnlatched': bool, 'canValid': bool, 'canTimeout': bool,
                 'steerFaultTemporary': bool, 'steerFaultPermanent': bool,
                 'brakeHoldActive': bool, 'parkingBrake': bool, 'brakePressed': bool, 'standstill': bool,
                 'vehicleSensorsInvalid': bool, 'accFaulted': bool, 'carFaultedNonCritical': bool,
                 'espDisabled': bool, 'stockAeb': bool, 'stockFcw': bool},
    'deviceState': {'started': bool, 'networkType': str, 'networkStrength': str,
                    'networkMetered': bool, 'thermalStatus': str, 'freeSpacePercent': (0, 100),
                    'memoryUsagePercent': (0, 100), 'maxTempC': (-50, 150)},
    'peripheralState': {'voltage': (0, 60000), 'current': (0, 100000), 'pandaType': str},
    'pandaStates': {'ignitionLine': bool, 'ignitionCan': bool, 'faultStatus': str,
                    'heartbeatLost': bool, 'faults': list, 'voltage': (0, 60000)},
    'carParams': {'carFingerprint': str, 'carName': str},
    'onroadEvents': {'names': list},
}
BROADCAST_SERVICES = tuple(SERVICES)
SERVICES.update({
    'toyotaOdometer': {'native_value': (0, 2000000), 'unit': str, 'units_source': str,
                      'ui_units_code': (0, 3), 'display_units_code': (0, 7), 'dbc': str, 'bus': (0, 0),
                      'message': str, 'signal': str, 'platform': str},
    'toyotaEngine': {'rpm': (0, 12000), 'running': bool, 'dbc': str, 'bus': (0, 0)},
})
PARAMS = {'Version', 'GitCommit', 'GitBranch'}

class Invalid(ValueError): pass

def require(condition, message='Invalid payload'):
    if not condition: raise Invalid(message)

def number(x, lo, hi):
    require(type(x) in (int, float) and math.isfinite(x) and lo <= x <= hi)
    return x

def token(x):
    require(isinstance(x, str) and re.fullmatch(r'[A-Za-z0-9_.:/+-]{1,120}', x) is not None)
    return x

def uid(x):
    require(isinstance(x, str))
    try: require(str(uuid.UUID(x)) == x)
    except (ValueError, AttributeError): raise Invalid('Invalid ID')
    return x

def keys(obj, allowed, required=()):
    require(isinstance(obj, dict) and set(obj) <= set(allowed) and set(required) <= set(obj))

def fields(service, data):
    schema = SERVICES[service]
    keys(data, schema)
    for key, value in data.items():
        kind = schema[key]
        if kind is bool: require(type(value) is bool)
        elif kind is str: token(value)
        elif kind is list:
            require(isinstance(value, list) and len(value) <= 32)
            for v in value: token(v)
        else: number(value, *kind)
    if service=='toyotaOdometer':
        require(set(data)==set(schema))
        require(data['platform']=='TOYOTA_COROLLA_TSS2' and data['dbc']=='toyota_nodsu_pt_generated')
        require(data['message']=='UI_SETTING' and data['signal']=='ODOMETER')
        require(data['native_value']==int(data['native_value']))
        require((data['unit'],data['units_source'],data['ui_units_code']) in
                (('km','UI_SETTING.UNITS',1),('mi','UI_SETTING.UNITS',2),
                 ('mi','corolla_tss2_us_passive_validation',0),('unknown','unknown',0),('unknown','unknown',3)))
        if data['units_source']=='corolla_tss2_us_passive_validation': require(data['display_units_code']==3)
    if service=='toyotaEngine':
        require(set(data)==set(schema) and data['dbc']=='toyota_nodsu_pt_generated')
    return data

def diagnostics(data):
    keys(data, SERVICES)
    for service, sample in data.items():
        keys(sample, ('observed_at', 'values'), ('observed_at', 'values'))
        number(sample['observed_at'], 0, time.time() + 300)
        fields(service, sample['values'])
    return data

def trip(data):
    keys(data, ('id','started_at','ended_at','distance_m','observed_seconds','elapsed_seconds','gaps','complete'),
         ('id','started_at','ended_at','distance_m','observed_seconds','elapsed_seconds','gaps','complete'))
    uid(data['id']); number(data['started_at'], 0, time.time()+300)
    number(data['ended_at'], data['started_at'], time.time()+300)
    number(data['distance_m'], 0, 5_000_000)
    number(data['elapsed_seconds'], 0, 172800)
    number(data['observed_seconds'], 0, data['elapsed_seconds'] + 0.01)
    number(data['gaps'], 0, 1000000)
    require(type(data['complete']) is bool)
    require(data['distance_m'] <= data['observed_seconds'] * 100 + 1)
    return data

def snapshot(data, now=None):
    now = now or time.time()
    keys(data, ('schema_version','id','captured_at','trigger','diagnostics','trip','collector'),
         ('schema_version','id','captured_at','trigger','diagnostics','collector'))
    require(type(data['schema_version']) is int and data['schema_version'] == 1)
    uid(data['id']); number(data['captured_at'], now-14*86400, now+300)
    require(data['trigger'] in ('ignition_off','daily','job','recovery','log_recovery'))
    diagnostics(data['diagnostics'])
    for sample in data['diagnostics'].values():
        require(sample['observed_at'] <= data['captured_at']+1)
    keys(data['collector'], ('version','dropped_snapshots','outbox_depth','interrupted_trips','passive_decoder_ready','passive_decoder_errors'), ('version',))
    require(data['collector']['version'] == 1)
    for k,v in data['collector'].items(): number(v, 0, 100000000)
    if data.get('trip') is not None:
        trip(data['trip']); require(now-14*86400 <= data['trip']['ended_at'] <= data['captured_at']+1)
    return data

def job(data):
    keys(data, ('type','params','idempotency_key','ttl_seconds'), ('type','params','idempotency_key'))
    require(data['type'] in ('snapshot','get_message','get_params','ping'))
    uid(data['idempotency_key']); number(data.get('ttl_seconds',900), 60, 3600)
    p=data['params']
    if data['type']=='get_message':
        keys(p, ('service',), ('service',)); require(p['service'] in SERVICES)
    elif data['type']=='get_params':
        keys(p, ('keys',), ('keys',)); require(isinstance(p['keys'],list) and 0 < len(p['keys']) <= 3)
        require(all(k in PARAMS for k in p['keys']))
    else: keys(p, ())
    return data

def job_result(kind, params, data):
    keys(data, ('lease_token','ok','data','error'), ('lease_token','ok'))
    uid(data['lease_token']); require(type(data['ok']) is bool)
    if not data['ok']:
        require(data.get('error') in ('unavailable','timeout','invalid_request','outbox_full'))
        require('data' not in data); return data
    require('error' not in data and 'data' in data)
    d=data['data']
    if kind=='snapshot': keys(d, ('snapshot_id',), ('snapshot_id',)); uid(d['snapshot_id'])
    elif kind=='ping': keys(d, ('at',), ('at',)); number(d['at'],0,time.time()+300)
    elif kind=='get_message':
        keys(d, ('observed_at','values'), ('observed_at','values'))
        number(d['observed_at'],time.time()-60,time.time()+300); fields(params['service'],d['values'])
    else:
        keys(d,params['keys'])
        for v in d.values(): token(v)
    return data

GPS_SERVICES = ('gpsLocation', 'gpsLocationExternal')
LOCATION_RETENTION = 7 * 86400

def location(data, now=None):
    now = time.time() if now is None else now
    keys(data, ('latitude','longitude','accuracy_m','captured_at','source'),
         ('latitude','longitude','accuracy_m','captured_at','source'))
    number(data['latitude'],-90,90); number(data['longitude'],-180,180)
    number(data['accuracy_m'],0.01,100)
    number(data['captured_at'],now-LOCATION_RETENTION,now+300)
    require(data['source'] in GPS_SERVICES)
    return data
