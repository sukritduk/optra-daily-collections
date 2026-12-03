def corporate_menu(request):
    u = getattr(request, "user", None)
    if u is None or not u.is_authenticated or not u.has_feature("corporate_logs"):
        return {}
    from .models import Corporate
    return {"corporate_menu": list(Corporate.objects.only("id", "name"))}
