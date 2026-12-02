from .models import FEATURES


def features(request):
    u = getattr(request, "user", None)
    if u is None or not u.is_authenticated:
        return {"can": {}}
    return {"can": {f: u.has_feature(f) for f in FEATURES}}
