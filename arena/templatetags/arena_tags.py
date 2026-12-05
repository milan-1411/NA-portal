from django import template

register = template.Library()


@register.filter
def waiting_count(entries):
    return sum(1 for e in entries if getattr(e, "position", None))


@register.filter
def get_item(d, key):
    return d.get(key) if d else None
