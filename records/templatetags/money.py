from django import template

from records.services import format_rupees

register = template.Library()


@register.filter
def rupees(paise):
    return format_rupees(paise or 0)


@register.filter
def get_item(d, key):
    return d.get(key) if d else None
