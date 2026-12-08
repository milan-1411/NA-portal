from django import template

register = template.Library()


@register.filter
def waiting_count(entries):
    return sum(1 for e in entries if getattr(e, "position", None))


@register.filter
def get_item(d, key):
    return d.get(key) if d else None


@register.simple_tag(takes_context=True)
def ranked_prefs(context, investor):
    """An investor's preferences as [(rank, sector, implicit)], with "Other" as the implicit last one.

    Usage: {% ranked_prefs inv as prefs %}. The "Other" sector is looked up once per page.
    """
    if not investor:
        return []
    root = context.dicts[0]
    if "_other_sector" not in root:
        from directory.models import OTHER_SECTOR_CODE
        from events.models import Sector

        root["_other_sector"] = Sector.objects.filter(code=OTHER_SECTOR_CODE).first() or False
    return investor.ranked_preferences(other_sector=root["_other_sector"] or False)
