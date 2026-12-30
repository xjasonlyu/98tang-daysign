import os
import time

import httpx


class CaptchaError(Exception):
    """Raised when the captcha cannot be loaded or solved."""


# 2captcha is used as a simple image-captcha solver (no extra pip deps).
_2CAPTCHA_API_KEY_ENVS = ('2CAPTCHA_API_KEY', 'TWOCAPTCHA_API_KEY')
_2CAPTCHA_SUBMIT_URL = 'https://2captcha.com/in.php'
_2CAPTCHA_RETRIEVE_URL = 'https://2captcha.com/res.php'


def _api_key() -> str:
    for env in _2CAPTCHA_API_KEY_ENVS:
        if key := os.getenv(env):
            return key
    raise CaptchaError('2captcha API key not set, define 2CAPTCHA_API_KEY')


def _solve_with_2captcha(img_b64: str) -> str:
    """Submit a base64 captcha image to 2captcha and wait for the answer."""
    api_key = _api_key()

    r = httpx.post(_2CAPTCHA_SUBMIT_URL,
                   data={'key': api_key, 'method': 'base64', 'body': img_b64},
                   timeout=30)
    r.raise_for_status()
    result = r.text.strip()
    if not result.startswith('OK'):
        raise CaptchaError(f'2captcha submit failed: {result}')
    task_id = result.split(':', 1)[1]

    # 2captcha usually needs a few seconds to solve; poll until we get one.
    for _ in range(30):
        r = httpx.get(_2CAPTCHA_RETRIEVE_URL,
                      params={'key': api_key, 'action': 'get', 'id': task_id},
                      timeout=30)
        r.raise_for_status()
        result = r.text.strip()
        if result.startswith('OK'):
            answer = result.split(':', 1)[1]
            if answer not in ('CAPCHA_NOT_READY', ''):
                return answer
        time.sleep(3)
    raise CaptchaError('timed out waiting for the 2captcha result')


def resolve_captcha(captcha: dict) -> dict:
    """
    Solve the captcha described by ``captcha`` (the JSON payload returned by
    ``misc.php?mod=captcha``) and return the form data used to submit the
    answer.

    :param captcha: e.g. ``{'data': {'type': 'image', 'img': 'data:image/png;base64,...'}}``
    :return: form fields to POST, e.g. ``{'imgcode': '1234'}```
    """
    data = captcha.get('data') or {}
    if data.get('type') != 'image':
        raise CaptchaError(f'unsupported captcha type: {data.get("type")}')

    img = data.get('img') or ''
    if ',' not in img:
        raise CaptchaError('malformed captcha image data')
    img_b64 = img.split(',', 1)[1]

    answer = _solve_with_2captcha(img_b64)
    if not answer:
        raise CaptchaError('captcha solver returned an empty answer')

    # Discuz expects the answer to be submitted in the ``imgcode`` field.
    return {'imgcode': answer}
