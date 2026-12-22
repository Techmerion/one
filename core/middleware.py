from django.conf import settings


class SecurityHeadersMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Hashed static files may be cached; everything else is private and never stored.
        if not request.path.startswith(settings.STATIC_URL):
            response["Cache-Control"] = "no-store"
        # same-origin, not no-referrer: other sites still get nothing, but a form the browser posts itself (the
        # terms, the bank pack) then carries this site's Origin. Under no-referrer browsers post such a form with
        # `Origin: null`, and the CSRF check rightly refuses that.
        response["Referrer-Policy"] = "same-origin"
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response["Permissions-Policy"] = "camera=(self), microphone=(self), geolocation=(), payment=()"
        # Everything the app loads is its own; isolate it from other origins.
        response["Cross-Origin-Embedder-Policy"] = "require-corp"
        response["Cross-Origin-Resource-Policy"] = "same-origin"
        if "Content-Security-Policy" not in response:
            response["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
                "font-src 'self'; media-src 'self' blob:; connect-src 'self'; frame-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
            )
        return response


class DeviceBindingMove:
    """A session's device binding sent under its old name is set again under
    the __Host- one, and the old cookie is removed. A binding the view itself set (a sign-in or an activation turned
    the session round) is the newer one and stays."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        moved = getattr(request, "moved_device_binding", None)
        if moved:
            from core.http import OLD_BINDING_COOKIE, set_device_binding

            if settings.DEVICE_BINDING_COOKIE not in response.cookies:
                set_device_binding(response, moved)
            response.delete_cookie(OLD_BINDING_COOKIE)
        return response


class FileBudget:
    """A large request body reserves its share of the file budget before any of it is read (core/capacity.py): the CSRF
    check that comes next parses the body, and Django writes its files into /tmp, which is memory in the container.
    With no room after a short wait the body is read and dropped unparsed, so the proxy has an answer to pass on, and
    the answer is 503 with Retry-After and words the page shows."""

    def __init__(self, get_response):
        from core import capacity  # here, so its request signals are connected before the first request

        self.get_response, self.capacity = get_response, capacity

    def __call__(self, request):
        capacity = self.capacity
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        try:
            capacity.for_upload(length)
        except capacity.Busy as busy:
            from core.http import failure

            while request.read(64 * 1024):
                pass
            return failure(busy)
        return self.get_response(request)
