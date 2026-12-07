import hashlib
from pathlib import Path
import tempfile
import types
import unittest
import native_compat as compat

class NativeProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'module'
        build_id = bytes.fromhex('ab' * 20 + '00' * 12)
        module = bytearray(256)
        module[:4] = b'NSO0'
        module[0x40:0x60] = build_id
        self.path.write_bytes(module)
        self.m = types.SimpleNamespace(image=bytearray(128), text=(0,64), rodata=(64,32),
            syms=[('',0,0,0,0),('vmp_recomp_camera_find',0x22,0,0,0),('vmp_recomp_name_ready',0x22,0,0,0)],
            relocs=[(64,1025,1,0),(72,1025,2,0)])
        self.m.image[8:12] = b'test'
        self.profile = {'schema':compat.NATIVE_SCHEMA_V1, 'abi_revision':compat.ABI_REVISION,
            'build_id':compat.canonical_build_id(build_id), 'sha256':hashlib.sha256(module).hexdigest(),
            'camera_query_returns':[12, 16, 20], 'switch_tables':[], 'additional_function_entries':[],
            'witnesses':[(8,b'test'.hex())], 'name_preservation_verified':True}

    def validate(self):
        return compat._validate_bound_profile(self.m, self.path, self.profile)

    def test_valid(self):
        self.assertEqual(self.validate(), compat.normalize_profile(self.profile))

    def test_wrong_build_identity(self):
        self.profile['build_id'] = '00' * 20
        with self.assertRaisesRegex(ValueError, 'build ID'):
            self.validate()

    def test_wrong_hash(self):
        module = bytearray(self.path.read_bytes())
        module[-1] = 1
        self.path.write_bytes(module)
        with self.assertRaisesRegex(RuntimeError, 'hash/build ID mismatch'):
            self.validate()
    def test_missing_import(self):
        self.m.syms.pop()
        with self.assertRaisesRegex(RuntimeError, 'Partial native compatibility ABI'):
            self.validate()
    def test_ambiguous_import(self):
        self.m.syms.append(self.m.syms[1])
        with self.assertRaisesRegex(RuntimeError, 'import ambiguous'):
            self.validate()
    def test_bad_relocation(self):
        self.m.relocs[0]=(128,1025,1,0)
        with self.assertRaisesRegex(RuntimeError, 'import relocation invalid'):
            self.validate()
    def test_changed_instruction(self):
        self.m.image[8]=0
        with self.assertRaisesRegex(RuntimeError, 'semantics changed'):
            self.validate()
    def test_name_unverified(self):
        self.profile['name_preservation_verified']=False
        with self.assertRaisesRegex(ValueError, 'name attestation required'):
            self.validate()
if __name__=='__main__': unittest.main()
