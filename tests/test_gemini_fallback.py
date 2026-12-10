"""Gemini 模型下架 / API 版本 — v13.8.0

迴歸案例：2026-12 起 AI 分析全部失敗，網頁顯示
  404 NOT_FOUND ... models/gemini-3.1-flash-lite-preview is not found for API version v1
原因有二：
  1. google-genai 3.x 對 Gemini API 預設改用 v1，預覽版模型只存在 v1beta；
     requirements 沒鎖版本，GitHub Actions 自動裝到 3.x 後全部 404
  2. 備援鏈只在 503/429 時換模型，404 被當成不可重試直接 raise → gemini-2.5-flash 從沒被試過
"""
import importlib.util
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_404 = ("404 NOT_FOUND. {'error': {'code': 404, 'message': 'models/gemini-3.1-flash-lite-preview "
            "is not found for API version v1, or is not supported for generateContent. Call "
            "ModelService.ListModels to see the list of available models and their supported "
            "methods.', 'status': 'NOT_FOUND'}}")


@pytest.fixture(scope='module')
def ai():
    # 模組載入時若三把 key 都沒設會直接結束
    os.environ.setdefault('GOOGLE_API_KEY', 'test-key')
    spec = importlib.util.spec_from_file_location('ai_analyzer_test',
                                                  os.path.join(REPO, 'scripts', 'ai_analyzer.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeModels:
    def __init__(self, behavior, log):
        self.behavior, self.log = behavior, log

    def generate_content(self, model, contents, config=None):
        self.log.append(model)
        b = self.behavior.get(model, 'ok')
        if isinstance(b, Exception):
            raise b
        return f'OK from {model}'


class _FakeClient:
    def __init__(self, behavior, log):
        self.models = _FakeModels(behavior, log)


@pytest.fixture
def env(ai, monkeypatch):
    monkeypatch.setattr(ai, 'GEMINI_KEY_POOL', {'primary': 'k'})   # pool_size = 1
    monkeypatch.setattr(ai, '_client_key_name', lambda c: 'primary')
    monkeypatch.setattr(ai.time, 'sleep', lambda s: None)
    ai._BROKEN_MODELS_THIS_RUN.clear()
    yield ai
    ai._BROKEN_MODELS_THIS_RUN.clear()


class TestModelNotFound:
    def test_辨識實際錯誤訊息(self, ai):
        assert ai._is_model_not_found(REAL_404)

    @pytest.mark.parametrize('msg', ['503 UNAVAILABLE overloaded', '429 RESOURCE_EXHAUSTED',
                                     '400 INVALID_ARGUMENT', ''])
    def test_其他錯誤不算(self, ai, msg):
        assert not ai._is_model_not_found(msg)


class TestFallback:
    def test_404時改用下一個模型(self, env):
        log = []
        client = _FakeClient({env.MODEL_FLASH: Exception(REAL_404)}, log)
        r = env.gemini_generate_with_retry(client, 'p', model=env.MODEL_FLASH)
        assert r == 'OK from gemini-3.1-flash-lite-preview'
        assert log == ['gemini-3.1-flash-lite', 'gemini-3.1-flash-lite-preview']

    def test_連續404一路降到保底模型(self, env):
        log = []
        client = _FakeClient({'gemini-3.1-flash-lite': Exception(REAL_404),
                              'gemini-3.1-flash-lite-preview': Exception(REAL_404)}, log)
        assert env.gemini_generate_with_retry(client, 'p').endswith('gemini-2.5-flash')

    def test_下架模型本輪標記略過_不重複浪費請求(self, env):
        log = []
        client = _FakeClient({env.MODEL_FLASH: Exception(REAL_404)}, log)
        env.gemini_generate_with_retry(client, 'p', model=env.MODEL_FLASH)
        log.clear()
        env.gemini_generate_with_retry(client, 'p', model=env.MODEL_FLASH)
        assert log == ['gemini-3.1-flash-lite-preview']

    def test_真正不可重試的錯誤仍然丟出(self, env):
        client = _FakeClient({env.MODEL_FLASH: Exception('400 INVALID_ARGUMENT bad prompt')}, [])
        with pytest.raises(Exception, match='INVALID_ARGUMENT'):
            env.gemini_generate_with_retry(client, 'p', model=env.MODEL_FLASH)


class TestConfig:
    def test_client固定用v1beta(self, ai, monkeypatch):
        monkeypatch.setattr(ai, 'GEMINI_KEY_POOL', {'primary': 'dummy'})
        c = ai._build_client('primary')
        assert c._api_client._http_options.api_version == 'v1beta'

    def test_主模型用正式版(self, ai):
        assert ai.MODEL_FLASH == 'gemini-3.1-flash-lite'
        assert not ai.MODEL_FLASH.endswith('-preview')
        assert ai.MODEL_FALLBACK_CHAIN[-1] == 'gemini-2.5-flash'

    def test_套件鎖大版本(self):
        req = open(os.path.join(REPO, 'scripts', 'requirements.txt'), encoding='utf-8').read()
        line = next(l for l in req.splitlines() if l.startswith('google-genai'))
        assert '<4' in line, '未鎖版本 → 自動升級到改了預設 API 版本的大版本'
