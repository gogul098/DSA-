import threading
from unittest import mock

from django.test import SimpleTestCase

from core import queue_manager as qm


class QueueManagerTestCase(SimpleTestCase):
    def setUp(self):
        qm.reset()
        self.addCleanup(qm.reset)


class FifoOrderTests(QueueManagerTestCase):
    def test_patients_are_served_in_arrival_order(self):
        for session in ('a', 'b', 'c'):
            qm.add_to_queue('Cardiology', session)

        served = [qm.remove_from_queue('Cardiology') for _ in range(3)]

        self.assertEqual(served, ['a', 'b', 'c'])

    def test_positions_are_one_based_and_shift_when_the_front_is_served(self):
        for session in ('a', 'b', 'c'):
            qm.add_to_queue('Neurology', session)
        self.assertEqual(
            [qm.get_queue_position('Neurology', s) for s in ('a', 'b', 'c')], [1, 2, 3]
        )

        qm.remove_from_queue('Neurology')

        self.assertEqual(qm.get_queue_position('Neurology', 'a'), -1)
        self.assertEqual(qm.get_queue_position('Neurology', 'b'), 1)
        self.assertEqual(qm.get_queue_position('Neurology', 'c'), 2)
        self.assertEqual(qm.get_queue_count('Neurology'), 2)

    def test_ticket_numbers_do_not_affect_the_order_of_service(self):
        # Hand out tickets in descending order; service must still be FIFO.
        tickets = iter(['P-9000', 'P-5000', 'P-1000'])
        with mock.patch.object(qm, 'generate_queue_number', lambda: next(tickets)):
            for session in ('first', 'second', 'third'):
                qm.add_to_queue('Cardiology', session)

        self.assertEqual(
            qm.get_queue_snapshot('Cardiology'),
            [
                {'position': 1, 'queue_number': 'P-9000'},
                {'position': 2, 'queue_number': 'P-5000'},
                {'position': 3, 'queue_number': 'P-1000'},
            ],
        )
        self.assertEqual(qm.remove_from_queue('Cardiology'), 'first')

    def test_each_specialty_has_its_own_queue(self):
        qm.add_to_queue('Cardiology', 'heart')
        qm.add_to_queue('Neurology', 'head')

        self.assertEqual(qm.get_queue_position('Cardiology', 'heart'), 1)
        self.assertEqual(qm.get_queue_position('Neurology', 'head'), 1)
        self.assertEqual(qm.get_queue_position('Neurology', 'heart'), -1)
        self.assertEqual(qm.get_queue_count('General Physician'), 0)
        self.assertEqual(qm.remove_from_queue('Neurology'), 'head')
        self.assertEqual(qm.get_queue_count('Cardiology'), 1)


class EmptyAndUnknownTests(QueueManagerTestCase):
    def test_empty_queue(self):
        self.assertIsNone(qm.remove_from_queue('Cardiology'))
        self.assertEqual(qm.get_queue_count('Cardiology'), 0)
        self.assertEqual(qm.get_queue_snapshot('Cardiology'), [])
        self.assertEqual(qm.get_queue_position('Cardiology', 'nobody'), -1)
        self.assertIsNone(qm.get_queue_number('nobody'))
        self.assertFalse(qm.is_in_any_queue('nobody'))

    def test_unknown_specialty_is_ignored_without_allocating_a_ticket(self):
        self.assertIsNone(qm.add_to_queue('Dentistry', 'a'))

        self.assertIsNone(qm.get_queue_number('a'))
        self.assertFalse(qm.is_in_any_queue('a'))
        self.assertEqual(qm.get_queue_count('Dentistry'), 0)
        self.assertEqual(qm.get_queue_position('Dentistry', 'a'), -1)
        self.assertIsNone(qm.remove_from_queue('Dentistry'))
        self.assertEqual(qm.get_queue_snapshot('Dentistry'), [])

    def test_missing_session_key_is_not_in_any_queue(self):
        qm.add_to_queue('Cardiology', 'a')

        self.assertEqual(qm.get_queue_position('Cardiology', None), -1)
        self.assertIsNone(qm.find_specialty(None))


class MembershipTests(QueueManagerTestCase):
    def test_joining_twice_keeps_the_place_and_the_ticket(self):
        first = qm.add_to_queue('Cardiology', 'a')
        qm.add_to_queue('Cardiology', 'b')

        again = qm.add_to_queue('Cardiology', 'a')

        self.assertEqual(again, first)
        self.assertEqual(qm.get_queue_count('Cardiology'), 2)
        self.assertEqual(qm.get_queue_position('Cardiology', 'a'), 1)

    def test_a_session_waits_in_one_queue_at_a_time(self):
        ticket = qm.add_to_queue('Cardiology', 'a')

        self.assertEqual(qm.add_to_queue('Neurology', 'a'), ticket)

        self.assertEqual(qm.find_specialty('a'), 'Cardiology')
        self.assertEqual(qm.get_queue_count('Neurology'), 0)

    def test_status_is_reported_in_one_read(self):
        qm.add_to_queue('Cardiology', 'a')
        ticket = qm.add_to_queue('Cardiology', 'b')

        self.assertEqual(
            qm.get_patient_status('Cardiology', 'b'),
            {'position': 2, 'total': 2, 'queue_number': ticket},
        )
        self.assertEqual(
            qm.get_patient_status('Cardiology', 'stranger'),
            {'position': -1, 'total': 2, 'queue_number': None},
        )


class TicketTests(QueueManagerTestCase):
    def test_ticket_format_and_range(self):
        ticket = qm.add_to_queue('Cardiology', 'a')

        self.assertRegex(ticket, r'^P-\d{4}$')
        self.assertTrue(qm.QUEUE_NUMBER_MIN <= int(ticket[2:]) <= qm.QUEUE_NUMBER_MAX)
        self.assertEqual(qm.get_queue_number('a'), ticket)

    def test_waiting_patients_never_share_a_ticket(self):
        # A range of 50 with 50 patients forces many collisions and redraws.
        with mock.patch.multiple(qm, QUEUE_NUMBER_MIN=1000, QUEUE_NUMBER_MAX=1049):
            tickets = [qm.add_to_queue('General Physician', f's{i}') for i in range(50)]

        self.assertEqual(len(set(tickets)), 50)

    def test_ticket_is_freed_when_the_patient_is_served(self):
        qm.add_to_queue('Cardiology', 'a')

        qm.remove_from_queue('Cardiology')

        self.assertIsNone(qm.get_queue_number('a'))
        self.assertFalse(qm.is_in_any_queue('a'))

    def test_full_ticket_range_raises_instead_of_hanging(self):
        # Before the fix, the uniqueness loop never ended once every number
        # had been handed out, and numbers were never handed back.
        with mock.patch.multiple(qm, QUEUE_NUMBER_MIN=1000, QUEUE_NUMBER_MAX=1002):
            for session in ('a', 'b', 'c'):
                qm.add_to_queue('Cardiology', session)

            with self.assertRaises(qm.QueueNumbersExhausted):
                qm.add_to_queue('Cardiology', 'd')
            self.assertFalse(qm.is_in_any_queue('d'))
            self.assertEqual(qm.get_queue_count('Cardiology'), 3)

    def test_served_patients_make_room_for_new_ones(self):
        with mock.patch.multiple(qm, QUEUE_NUMBER_MIN=1000, QUEUE_NUMBER_MAX=1001):
            first = qm.add_to_queue('Cardiology', 'a')
            qm.add_to_queue('Cardiology', 'b')
            qm.remove_from_queue('Cardiology')

            # Only the ticket that was just freed is available.
            self.assertEqual(qm.add_to_queue('Neurology', 'c'), first)


class ConcurrencyTests(QueueManagerTestCase):
    def test_concurrent_joins_lose_nobody_and_duplicate_no_ticket(self):
        barrier = threading.Barrier(8)

        def join(worker):
            barrier.wait()
            for i in range(50):
                qm.add_to_queue('General Physician', f'w{worker}-{i}')

        threads = [threading.Thread(target=join, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        snapshot = qm.get_queue_snapshot('General Physician')
        self.assertEqual(len(snapshot), 400)
        self.assertEqual(len({entry['queue_number'] for entry in snapshot}), 400)
        self.assertEqual([entry['position'] for entry in snapshot], list(range(1, 401)))


class AssignSpecialtyTests(SimpleTestCase):
    def test_each_symptom_maps_to_its_specialty(self):
        expected = {
            'Chest Pain': 'Cardiology',
            'Shortness of Breath': 'Cardiology',
            'Headache': 'Neurology',
            'Dizziness': 'Neurology',
            'Fever': 'General Physician',
            'Cough': 'General Physician',
        }
        for symptom, specialty in expected.items():
            with self.subTest(symptom=symptom):
                self.assertEqual(qm.assign_specialty([symptom]), specialty)

    def test_first_recognised_symptom_wins(self):
        self.assertEqual(qm.assign_specialty(['Headache', 'Chest Pain']), 'Neurology')
        self.assertEqual(qm.assign_specialty(['Chest Pain', 'Headache']), 'Cardiology')
        self.assertEqual(qm.assign_specialty(['Sore Toe', 'Dizziness']), 'Neurology')

    def test_no_recognised_symptom_falls_back_to_general_physician(self):
        self.assertEqual(qm.assign_specialty([]), 'General Physician')
        self.assertEqual(qm.assign_specialty(['Sore Toe']), 'General Physician')

    def test_every_mapped_specialty_has_a_queue(self):
        self.assertLessEqual(set(qm.SYMPTOM_SPECIALTY.values()), set(qm.PATIENT_QUEUES))
