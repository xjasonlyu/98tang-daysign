import base64
import http
import httpx
import logging
import time
import uuid
import urllib.parse


class FlareSolverrError(httpx.RequestError):
    pass


class FlareSolverrResponse(httpx.Response):

    def __enter__(self):
        self.read()
        return self

    def __exit__(self, *args):
        self.close()

    @classmethod
    def from_httpx_resp(cls, resp: httpx.Response):
        resp.__class__ = FlareSolverrResponse
        return resp


class FlareSolverr:

    def __init__(
        self,
        url: str,
        session_id: str = None,
        proxy_url: str = None,
        http_client: httpx.Client = None,
        timeout: int = None,
    ) -> None:
        self.url: str = url
        self.timeout: int = timeout
        self.proxy_url = proxy_url
        self.http_client: httpx.Client = http_client or httpx.Client()
        self.http_client.timeout = timeout
        self.session_id: str = None
        self.update_session(session_id=session_id)

    @staticmethod
    def random_session_id() -> str:
        return str(uuid.uuid4())

    def update_session(self, session_id=None) -> None:
        self.destroy_session()  # avoid leaking the previous session
        self.session_id = session_id or self.random_session_id()
        payload = {
            'cmd': 'sessions.create',
            'session': self.session_id
        }
        if self.proxy_url:
            payload['proxy'] = {"url": self.proxy_url}
        r = self.http_client.request(method='POST', url=self.url, json=payload)
        r.raise_for_status()
        print(f'session created: {r.json()}')

    def destroy_session(self) -> None:
        # each session keeps a browser running until it is destroyed.
        if not self.session_id:
            return
        payload = {
            'cmd': 'sessions.destroy',
            'session': self.session_id
        }
        try:
            r = self.http_client.request(
                method='POST', url=self.url, json=payload, timeout=30)
            r.raise_for_status()
            print(f'session destroyed: {self.session_id}')
        except httpx.HTTPError as e:
            # cleanup failure should never override the actual result
            print(f'failed to destroy session {self.session_id}: {e}')
        finally:
            self.session_id = None

    def close(self) -> None:
        self.destroy_session()
        self.http_client.close()

    def get(
        self,
        url: str,
        cookies: dict = {},
        **kwargs,
    ) -> FlareSolverrResponse:
        return self.request(method='GET', url=url, cookies=cookies, **kwargs)

    def post(
        self,
        url: str,
        cookies: dict = {},
        data: dict = {},
        **kwargs,
    ) -> FlareSolverrResponse:
        return self.request(method='POST', url=url, cookies=cookies, data=data, **kwargs)

    def request(
        self,
        method: str,
        url: str,
        *,
        cookies: dict = {},
        data=None,
        **kwargs,
    ) -> FlareSolverrResponse:
        payload = {
            'cmd': f'request.{method.lower()}',
            'url': url,
            'session': self.session_id,
            'maxTimeout': self.timeout or 120000,
            **kwargs,
        }
        if cookies:
            payload['cookies'] = [{'name': k, 'value': v} for
                                  k, v in cookies.items()]
        if method.lower() == 'post' and data is not None:
            payload['postData'] = f'$$post={base64.b64encode(data.encode()).decode()}' \
                if isinstance(data, str) else urllib.parse.urlencode(data)
        # make POST request
        with self.http_client.stream(method='POST', url=self.url, json=payload) as r:
            if r.read() and (results := r.json()) and (solution := results.get('solution')) is None:
                raise FlareSolverrError(results)

            # build a fake response
            resp = FlareSolverrResponse(
                status_code=solution['status'],
                headers=solution['headers'],
                content=solution['response'].encode(),
                request=httpx.Request(
                    method=method.upper(),
                    url=solution['url'],
                ),
            )
            resp.headers['User-Agent'] = solution['userAgent']
            for cookie in solution['cookies']:
                resp.cookies.set(
                    name=cookie['name'],
                    value=cookie['value'],
                    domain=cookie['domain'],
                )
            return resp


class FlareSolverrHTTPClient:

    HTTPX_USER_AGENT = httpx._client.USER_AGENT

    def __init__(
        self,
        url: str,
        session_id=None,
        timeout: int = 120000,
        proxy_url: str = None,
        **kwargs,
    ) -> None:

        self.fs = FlareSolverr(
            url=url,
            session_id=session_id,
            timeout=timeout,
            proxy_url=proxy_url,
        )
        self.http_client = httpx.Client(
            timeout=timeout, **kwargs,
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            self.fs.close()
        finally:
            self.http_client.close()

    @property
    def cookies(self) -> httpx.Cookies:
        return self.http_client.cookies

    @staticmethod
    def require_challenge(r: httpx.Response) -> bool:
        return r.status_code == http.HTTPStatus.FORBIDDEN \
            and (r.text.find('Just a moment...') > 0 or
                 r.headers.get('CF-Mitigated') == 'challenge')

    def preprocess_headers(self, headers: dict) -> httpx.Headers:
        headers = httpx.Headers(headers=headers)
        if self.http_client.headers.get(
                'User-Agent', self.HTTPX_USER_AGENT) != self.HTTPX_USER_AGENT:
            headers.pop('User-Agent', None)
        return headers

    # deprecated
    def update_cf_token(
        self,
        url: str,
        method: str = 'GET',
        retries: int = 5,
    ) -> None:
        while retries > 0:
            try:
                with self.fs.request(method=method, url=url) as r:
                    for cookie in r.cookies.jar:
                        self.http_client.cookies.set(
                            name=cookie.name,
                            value=cookie.value,
                            domain=cookie.domain,
                        )
                    self.http_client.headers['User-Agent'] = r.headers['User-Agent']
                    logging.info(f'CF-WAF-URL: {url}')
                    logging.info(f'CF-Cookies: {dict(r.cookies.items())}')
                    logging.info(f'User-Agent: {r.headers["User-Agent"]}')
                    return
            except FlareSolverrError as e:
                logging.warning(
                    f'Retry cf_clearance update after 10 seconds caused by error: {e}')
                time.sleep(10)  # wait for 10 seconds
                self.fs.update_session()  # force session id reset
                logging.info(
                    f'Reset flaresolverr session id to: {self.fs.session_id}')
            finally:
                retries -= 1
        raise FlareSolverrError(
            f'max CF challenge retries exceeded with URL: {url}')

    def get(
        self,
        url: str,
        **kwargs,
    ) -> FlareSolverrResponse:
        return self.request(method='GET', url=url, **kwargs)

    def post(
        self,
        url: str,
        **kwargs,
    ) -> FlareSolverrResponse:
        return self.request(method='POST', url=url, **kwargs)

    def request(
        self,
        url: str,
        **kwargs,
    ) -> FlareSolverrResponse:
        with self.stream(url=url, **kwargs) as r:
            return r

    def stream(
        self,
        method: str,
        url: str,
        *,
        headers: dict = {},
        **kwargs,
    ) -> FlareSolverrResponse:
        r = self.fs.request(
            method=method,
            url=url,
            cookies=self.http_client.cookies,
            **kwargs)
        # clear cookies after passing to flaresolverr.
        self.http_client.cookies.clear()
        return r
