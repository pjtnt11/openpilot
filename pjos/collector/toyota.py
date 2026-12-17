"""Fixed passive Toyota decoder. Never opens a CAN device or publishes messages."""
import math
from schema import fields

PLATFORM='TOYOTA_COROLLA_TSS2'
DBC='toyota_nodsu_pt_generated'
MESSAGES=('UI_SETTING','BODY_CONTROL_STATE_2','ENGINE_RPM')

def odometer_values(native, ui, display):
    unit,source='unknown','unknown'
    if ui in (1,2): unit,source=('km' if ui==1 else 'mi'),'UI_SETTING.UNITS'
    elif ui==0 and display==3:
        # This exact platform's 0x611 counter advanced once per 1608.4m in
        # recorded passive data. 0x610 also reported US miles throughout.
        # Do not generalize undefined code 0 to other platforms/display modes.
        unit,source='mi','corolla_tss2_us_passive_validation'
    return fields('toyotaOdometer',{'native_value':native,'unit':unit,'units_source':source,
        'ui_units_code':ui,'display_units_code':display,'dbc':DBC,'bus':0,
        'message':'UI_SETTING','signal':'ODOMETER','platform':PLATFORM})

class ToyotaReader:
    def __init__(self, platform, parser_factory=None):
        if platform!=PLATFORM: raise ValueError('Unverified vehicle platform')
        if parser_factory is None:
            from opendbc.can import CANParser
            parser_factory=CANParser
        self.parser=parser_factory(DBC,[(name,0) for name in MESSAGES],0)
        self.display=None
        # Fail closed if an installed DBC revision changes the verified layout.
        expected={'UI_SETTING':(1553,{'ODOMETER':(39,32,1,0),'UNITS':(26,2,1,0)}),
                  'BODY_CONTROL_STATE_2':(1552,{'UNITS':(63,3,1,0)}),
                  'ENGINE_RPM':(452,{'RPM':(7,16,.78125,0),'ENGINE_RUNNING':(27,1,1,0)})}
        for name,(address,signals) in expected.items():
            message=self.parser.dbc.name_to_msg[name]
            if message.address!=address or message.size!=8: raise ValueError('DBC message changed')
            for key,wanted in signals.items():
                s=message.sigs[key]
                if (s.start_bit,s.size,s.factor,s.offset)!=wanted or s.is_little_endian or s.is_signed!=(key=='RPM'): raise ValueError('DBC signal changed')
    def update(self,nanos,frames,now_mono,now_wall):
        # Only recently received frames, exact DLC, bus and fixed message set.
        age=now_mono-nanos/1e9
        if not math.isfinite(age) or not 0<=age<=2: return {}
        selected=[(a,bytes(d),bus) for a,d,bus in frames[:256]
                  if bus==0 and a in self.parser.addresses and len(d)==8]
        updated=self.parser.update([(nanos,selected)])
        at=now_wall-age; result={}
        if 1552 in updated: self.display=(at,int(self.parser.vl['BODY_CONTROL_STATE_2']['UNITS']))
        if 1553 in updated:
            v=self.parser.vl['UI_SETTING']; display=self.display[1] if self.display and 0<=at-self.display[0]<=10 else 0
            try:
                values=odometer_values(v['ODOMETER'],int(v['UNITS']),display)
                result['toyotaOdometer']={'observed_at':at,'values':values}
            except ValueError: pass
        if 452 in updated:
            v=self.parser.vl['ENGINE_RPM']
            try:
                values=fields('toyotaEngine',{'rpm':v['RPM'],'running':bool(v['ENGINE_RUNNING']),'dbc':DBC,'bus':0})
                result['toyotaEngine']={'observed_at':at,'values':values}
            except ValueError: pass
        return result

def installed_reader():
    """Read only the platform identifier; never serialize VIN or full Params."""
    from openpilot.common.params import Params
    from opendbc.car import structs
    raw=Params().get('CarParamsPersistent')
    if not raw: return None
    with structs.CarParams.from_bytes(raw) as cp: platform=cp.carFingerprint
    return ToyotaReader(platform)
