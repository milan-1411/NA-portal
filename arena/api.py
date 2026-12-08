"""Small read-only JSON API (Django REST Framework) for integrations and kiosks."""
from rest_framework.decorators import api_view
from rest_framework.response import Response

from events.models import Event

from . import services as svc


@api_view(["GET"])
def slot_state(request):
    event = Event.active()
    if not event or not event.current_slot_id:
        return Response({"slot": None, "tables": [], "waitlist": []})
    slot = event.current_slot
    tables = []
    for st in svc.table_states(slot):
        s = st.session
        tables.append({
            "table": st.table.number, "status": st.status, "reasons": st.reasons,
            "investor": st.investor.full_name if st.investor else None,
            "preferences": [sec.name for _, sec, _ in st.preferences],
            "startup": s.startup.name if s else None, "round": s.round_number if s else None,
            "started_at": s.started_at if s else None, "planned_end": s.planned_end if s else None,
        })
    waitlist = [{"position": e.position, "startup": e.startup.name, "registration_id": e.startup.registration_id,
                 "sector": e.startup.sector.name, "rounds_completed": e.startup.rounds_completed,
                 "status": e.status} for e in svc.waitlist(slot)]
    return Response({"slot": slot.label, "tables": tables, "waitlist": waitlist})
