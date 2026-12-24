import json

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from .queue_manager import SPECIALTIES, get_patient_status


def group_name_for(specialty):
    """Channel-layer group shared by everyone watching one specialty queue."""
    return f'queue_{specialty.replace(" ", "_")}'


class QueueConsumer(AsyncWebsocketConsumer):
    """Pushes queue changes for one specialty to a patient or a doctor.

    The patient is identified by the Django session cookie sent with the
    WebSocket handshake, never by anything the client puts in a message, so
    one client cannot ask about, or learn, another patient's session.
    """

    room_group_name = None

    async def connect(self):
        specialty = self.scope['url_route']['kwargs']['specialty']
        if specialty not in SPECIALTIES:
            await self.close()
            return

        self.specialty = specialty
        session = self.scope.get('session')
        self.session_key = getattr(session, 'session_key', None)
        self.room_group_name = group_name_for(specialty)

        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name
        )

        await self.accept()

    async def disconnect(self, close_code):
        # A rejected connection never joined a group.
        if self.room_group_name is not None:
            await self.channel_layer.group_discard(
                self.room_group_name,
                self.channel_name
            )

    async def receive(self, text_data=None, bytes_data=None):
        try:
            data = json.loads(text_data or '')
        except ValueError:
            return
        if isinstance(data, dict) and data.get('action') == 'get_position':
            await self.send_position('position_update')

    async def queue_update(self, event):
        """Group message sent by the views whenever the queue changes."""
        await self.send_position('queue_update')

    async def send_position(self, message_type):
        status = await sync_to_async(get_patient_status)(self.specialty, self.session_key)
        await self.send(text_data=json.dumps({'type': message_type, **status}))
