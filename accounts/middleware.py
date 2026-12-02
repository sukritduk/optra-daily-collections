from django.shortcuts import redirect
from django.urls import reverse


class RequireTwoStepMiddleware:
    """Every signed-in page needs the second step (authenticator code) done.

    A signed-in user who has not finished the code step is sent to set it up
    (first login) or to enter the code. Only the sign-in pages themselves and
    static files are reachable before that.
    """

    OPEN_PREFIXES = ("/accounts/", "/static/", "/privacy/", "/terms/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and not request.path.startswith(self.OPEN_PREFIXES):
            if not user.is_verified():
                return redirect(reverse("accounts:two_step"))
            if user.must_change_password:
                return redirect(reverse("accounts:password_change"))
        return self.get_response(request)
