def banners(request):
    u = getattr(request, "user", None)
    if u is None or not u.is_authenticated or not u.is_superadmin:
        return {}
    from .jobs import summary_problem
    from .models import BackupLog
    out = {}
    problem = summary_problem()
    if problem:
        out["summary_problem"] = {"date": problem[0], "error": problem[1]}
    last = BackupLog.objects.filter(kind__in=["full", "db"]).order_by("-started_at").first()
    if last and not last.ok:
        out["backup_problem"] = last
    return out
