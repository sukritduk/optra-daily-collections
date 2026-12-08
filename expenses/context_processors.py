def expenses_menu(request):
    """Show the Expenses menu item only to people who can use it."""
    u = getattr(request, "user", None)
    if u is None or not u.is_authenticated or u.is_therapist:
        return {}
    if u.has_feature("view_expenses"):
        return {"expenses_menu": True}
    if u.has_feature("submit_expense") and u.allowed_clinics().filter(active=True, expenses_enabled=True).exists():
        return {"expenses_menu": True}
    return {}
