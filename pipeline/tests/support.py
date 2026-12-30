"""Shared by the tests."""
from unittest.mock import patch

import pipeline
from common import atomic_json, load_json


def use_settings(test, **changes):
    """Give this test a settings file of its own, starting from the shipped one. None drops a key."""
    path = test.repo/'.pipeline/settings.json'
    settings = {k: v for k, v in dict(load_json(pipeline.SETTINGS), **changes).items() if v is not None}
    atomic_json(path, settings)
    patcher = patch.object(pipeline, 'SETTINGS', path)
    patcher.start()
    test.addCleanup(patcher.stop)
    return settings
