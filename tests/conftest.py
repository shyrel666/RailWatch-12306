import unittest

import pytest


@pytest.fixture(scope="module", autouse=True)
def cleanup_unittest_module():
    # pytest runs setUpModule but leaves enterModuleContext patches (e.g. the
    # in-memory keychain) active in subsequent modules.
    yield
    unittest.doModuleCleanups()
