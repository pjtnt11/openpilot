import pathlib,sys,unittest,uuid
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
from schema import Invalid,fields,job
from collector.toyota import odometer_values,ToyotaReader
from collector.core import project

class ToyotaTests(unittest.TestCase):
    def test_units_and_undefined_code_are_not_guessed(self):
        self.assertEqual(odometer_values(75148,0,3)['unit'],'mi')
        self.assertEqual(odometer_values(75148,1,1)['unit'],'km')
        self.assertEqual(odometer_values(75148,2,3)['unit'],'mi')
        for ui,display in ((0,0),(0,1),(0,4),(3,3)):
            self.assertEqual(odometer_values(75148,ui,display)['unit'],'unknown')
        for native in (-1,float('nan'),75148.5,2000001):
            with self.assertRaises(Invalid): odometer_values(native,0,3)
        with self.assertRaises(ValueError):ToyotaReader('TOYOTA_RAV4_TSS2')
    def test_strict_projection_and_job_bounds(self):
        valid=odometer_values(75148,0,3)
        for key,value in [('raw_can','secret'),('latitude',1),('vin','secret'),('units_source','guess'),('platform','other')]:
            with self.assertRaises(Invalid):fields('toyotaOdometer',dict(valid,**{key:value}))
        for service in ('toyotaOdometer','toyotaEngine'):
            job({'type':'get_message','params':{'service':service},'idempotency_key':str(uuid.uuid4())})
        with self.assertRaises(Invalid): job({'type':'get_message','params':{'service':'toyotaEngine','address':452},'idempotency_key':str(uuid.uuid4())})
        class Car: fuelGauge=0.;accFaulted=True;vehicleSensorsInvalid=False
        self.assertEqual(project('carState',Car()),{'accFaulted':True,'vehicleSensorsInvalid':False})
