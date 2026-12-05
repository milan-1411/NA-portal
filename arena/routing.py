from django.urls import path

from .consumers import SlotConsumer

websocket_urlpatterns = [path("ws/slot/<int:slot_id>/", SlotConsumer.as_asgi())]
