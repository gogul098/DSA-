from types import SimpleNamespace

from asgiref.sync import sync_to_async
from channels.layers import channel_layers, get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.test import SimpleTestCase, override_settings

from core import queue_manager as qm
from core.consumers import group_name_for
from core.routing import websocket_urlpatterns
from core.views import broadcast_queue_update

IN_MEMORY_LAYER = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}

application = URLRouter(websocket_urlpatterns)


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class QueueConsumerTests(SimpleTestCase):
    def setUp(self):
        qm.reset()
        self.addCleanup(qm.reset)
        # Start every test with a fresh in-memory layer and no groups.
        channel_layers.backends.clear()

    async def connect(self, specialty, session_key=None):
        communicator = WebsocketCommunicator(application, f'/ws/queue/{specialty}/')
        # In production this is filled in from the session cookie by
        # channels' AuthMiddlewareStack (see healthnav/asgi.py).
        communicator.scope['session'] = SimpleNamespace(session_key=session_key)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        return communicator

    async def test_unknown_specialty_is_rejected(self):
        communicator = WebsocketCommunicator(application, '/ws/queue/Dentistry/')

        connected, _ = await communicator.connect()

        self.assertFalse(connected)
        self.assertEqual(get_channel_layer().groups, {})

    async def test_specialty_with_a_space_in_its_name_connects(self):
        communicator = await self.connect('General Physician')
        await communicator.disconnect()

    async def test_patient_can_ask_for_their_position(self):
        qm.add_to_queue('Cardiology', 'alice')
        ticket = qm.add_to_queue('Cardiology', 'bob')
        communicator = await self.connect('Cardiology', 'bob')

        await communicator.send_json_to({'action': 'get_position'})

        self.assertEqual(await communicator.receive_json_from(), {
            'type': 'position_update', 'position': 2, 'total': 2, 'queue_number': ticket,
        })
        await communicator.disconnect()

    async def test_position_comes_from_the_session_not_from_the_message(self):
        qm.add_to_queue('Cardiology', 'alice')
        communicator = await self.connect('Cardiology', 'mallory')

        await communicator.send_json_to({'action': 'get_position', 'session_key': 'alice'})

        reply = await communicator.receive_json_from()
        self.assertEqual(reply['position'], -1)
        self.assertIsNone(reply['queue_number'])
        await communicator.disconnect()

    async def test_malformed_messages_are_ignored(self):
        qm.add_to_queue('Cardiology', 'alice')
        communicator = await self.connect('Cardiology', 'alice')

        await communicator.send_to(text_data='this is not json')
        await communicator.send_to(text_data='[1, 2, 3]')
        await communicator.send_json_to({'action': 'something else'})
        await communicator.send_json_to({'action': 'get_position'})

        self.assertEqual((await communicator.receive_json_from())['position'], 1)
        await communicator.disconnect()

    async def test_each_client_is_told_only_its_own_position(self):
        qm.add_to_queue('Neurology', 'alice')
        qm.add_to_queue('Neurology', 'bob')
        alice = await self.connect('Neurology', 'alice')
        bob = await self.connect('Neurology', 'bob')
        doctor = await self.connect('Neurology')

        await sync_to_async(broadcast_queue_update)('Neurology')

        alice_update = await alice.receive_json_from()
        bob_update = await bob.receive_json_from()
        doctor_update = await doctor.receive_json_from()
        self.assertEqual((alice_update['type'], alice_update['position']), ('queue_update', 1))
        self.assertEqual(bob_update['position'], 2)
        self.assertEqual(doctor_update['position'], -1)
        for update in (alice_update, bob_update, doctor_update):
            self.assertEqual(set(update), {'type', 'position', 'total', 'queue_number'})
            self.assertEqual(update['total'], 2)
            self.assertNotIn('alice', str(update))
            self.assertNotIn('bob', str(update))
        for communicator in (alice, bob, doctor):
            await communicator.disconnect()

    async def test_accepted_patient_and_doctor_hear_about_an_emptied_queue(self):
        # The original broadcast looped over the remaining patients, so it
        # sent nothing at all when the last patient was accepted.
        qm.add_to_queue('Cardiology', 'alice')
        alice = await self.connect('Cardiology', 'alice')
        doctor = await self.connect('Cardiology')

        qm.remove_from_queue('Cardiology')
        await sync_to_async(broadcast_queue_update)('Cardiology')

        self.assertEqual(await alice.receive_json_from(), {
            'type': 'queue_update', 'position': -1, 'total': 0, 'queue_number': None,
        })
        self.assertEqual((await doctor.receive_json_from())['total'], 0)
        await alice.disconnect()
        await doctor.disconnect()

    async def test_updates_stay_within_one_specialty(self):
        cardiology = await self.connect('Cardiology', 'alice')
        neurology = await self.connect('Neurology', 'bob')

        await sync_to_async(broadcast_queue_update)('Cardiology')

        await cardiology.receive_json_from()
        self.assertTrue(await neurology.receive_nothing())
        await cardiology.disconnect()
        await neurology.disconnect()

    async def test_disconnect_leaves_the_group(self):
        communicator = await self.connect('Cardiology', 'alice')
        group = group_name_for('Cardiology')
        self.assertEqual(len(get_channel_layer().groups[group]), 1)

        await communicator.disconnect()

        self.assertFalse(get_channel_layer().groups.get(group))
