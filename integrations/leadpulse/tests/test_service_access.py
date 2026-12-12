"""Regression checks for the actual non-root bot identity, synthetic token only."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

spec=importlib.util.spec_from_file_location("access",Path(__file__).parents[1]/"service_access.py")
access=importlib.util.module_from_spec(spec);spec.loader.exec_module(access)


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="leadpulse-access-test-")
        self.base=Path(self.temp.name)
        os.chmod(self.base,0o755)
        self.directory=self.base/"secrets"
        self.directory.mkdir(mode=0o700)
        self.token=self.directory/"token"
        self.value="synthetic-regression-token-not-a-real-credential"
        self.token.write_text(self.value)
        os.chmod(self.token,0o600)
        self.user,self.uid,self.gid=access.service_identity()
        self.assertNotEqual(self.uid,0,"Regression must use a non-root service")

    def tearDown(self):
        self.temp.cleanup()

    def test_root_only_token_reproduces_failure_then_group_fix_restores_access(self):
        self.assertFalse(access.can_read_as(self.user,self.token))
        result=access.configure_secret_access(self.directory,self.token)
        self.assertTrue(result["service_read_verified"])
        self.assertTrue(access.can_read_as(self.user,self.token))
        self.assertEqual(self.token.stat().st_uid,0)
        self.assertEqual(self.token.stat().st_gid,self.gid)
        self.assertEqual(self.token.stat().st_mode & 0o777,0o640)
        self.assertEqual(self.directory.stat().st_mode & 0o777,0o750)

    def test_unrelated_user_cannot_read_token(self):
        access.configure_secret_access(self.directory,self.token)
        self.assertFalse(access.can_read_as("nobody",self.token))

    def test_repeat_does_not_rotate_or_modify_token(self):
        access.configure_secret_access(self.directory,self.token)
        access.configure_secret_access(self.directory,self.token)
        self.assertEqual(self.token.read_text(),self.value)

    def test_symlink_is_rejected(self):
        link=self.directory/"link"
        link.symlink_to(self.token)
        with self.assertRaises(ValueError):
            access.configure_secret_access(self.directory,link)


if __name__=="__main__":
    unittest.main(verbosity=2)
