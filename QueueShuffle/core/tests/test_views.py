from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from core import locator
from core import queue_manager as qm

IN_MEMORY_LAYER = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@override_settings(CHANNEL_LAYERS=IN_MEMORY_LAYER)
class ViewTestCase(TestCase):
    def setUp(self):
        qm.reset()
        self.addCleanup(qm.reset)

    def join(self, client, *symptoms):
        return client.post(reverse('patient_submit'), {'symptoms': list(symptoms)})


class PageSmokeTests(ViewTestCase):
    def test_static_pages_render(self):
        for name in ('home', 'patient_form', 'doctor_specialty_select', 'dijkstra_locator'):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)

    def test_home_links_to_every_section(self):
        response = self.client.get(reverse('home'))

        for name in ('patient_form', 'doctor_specialty_select', 'dijkstra_locator'):
            self.assertContains(response, f'href="{reverse(name)}"')

    def test_form_lists_every_symptom(self):
        response = self.client.get(reverse('patient_form'))

        for symptom in qm.SYMPTOM_SPECIALTY:
            self.assertContains(response, f'value="{symptom}"')

    def test_specialty_page_links_to_every_dashboard(self):
        response = self.client.get(reverse('doctor_specialty_select'))

        for specialty in qm.SPECIALTIES:
            url = reverse('doctor_dashboard', kwargs={'specialty': specialty})
            self.assertContains(response, f'href="{url}"')
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_locator_page_calls_the_api_route(self):
        response = self.client.get(reverse('dijkstra_locator'))

        self.assertContains(response, reverse('find_pharmacies_dijkstra_api'))


class PatientFlowTests(ViewTestCase):
    def test_get_on_submit_goes_back_to_the_form(self):
        self.assertRedirects(self.client.get(reverse('patient_submit')), reverse('patient_form'))

    def test_joining_routes_by_symptom_and_shows_the_ticket(self):
        response = self.join(self.client, 'Chest Pain')

        status_url = reverse('patient_status', kwargs={'specialty': 'Cardiology'})
        self.assertRedirects(response, status_url)
        self.assertEqual(qm.get_queue_count('Cardiology'), 1)

        page = self.client.get(status_url)
        ticket = qm.get_queue_number(self.client.session.session_key)
        self.assertContains(page, ticket)
        self.assertContains(page, '<strong id="position">1</strong>')
        self.assertContains(page, "You're Next!", html=False)

    def test_no_symptoms_joins_the_general_physician_queue(self):
        response = self.join(self.client)

        self.assertRedirects(
            response, reverse('patient_status', kwargs={'specialty': 'General Physician'})
        )
        self.assertEqual(qm.get_queue_count('General Physician'), 1)

    def test_second_patient_waits_behind_the_first(self):
        other = Client()
        self.join(self.client, 'Headache')
        self.join(other, 'Dizziness')

        page = other.get(reverse('patient_status', kwargs={'specialty': 'Neurology'}))

        self.assertContains(page, '<strong id="position">2</strong>')
        self.assertContains(page, '<strong id="total">2</strong>')
        self.assertContains(page, 'Waiting in Queue')

    def test_submitting_again_keeps_the_original_place(self):
        self.join(self.client, 'Chest Pain')

        response = self.join(self.client, 'Headache')

        self.assertRedirects(
            response, reverse('patient_status', kwargs={'specialty': 'Cardiology'})
        )
        self.assertEqual(qm.get_queue_count('Cardiology'), 1)
        self.assertEqual(qm.get_queue_count('Neurology'), 0)

    def test_status_page_of_another_specialty_redirects_to_the_right_one(self):
        self.join(self.client, 'Chest Pain')

        response = self.client.get(reverse('patient_status', kwargs={'specialty': 'Neurology'}))

        self.assertRedirects(
            response, reverse('patient_status', kwargs={'specialty': 'Cardiology'})
        )

    def test_status_page_for_a_visitor_who_is_not_waiting(self):
        page = self.client.get(reverse('patient_status', kwargs={'specialty': 'Cardiology'}))

        self.assertContains(page, 'You are not waiting in this queue.')
        self.assertNotContains(page, 'None')
        self.assertNotContains(page, 'WebSocket')

    def test_status_page_never_contains_the_session_key(self):
        self.join(self.client, 'Fever')

        page = self.client.get(reverse('patient_status', kwargs={'specialty': 'General Physician'}))

        self.assertNotContains(page, self.client.session.session_key)

    def test_full_queue_is_reported_instead_of_hanging(self):
        with mock.patch.multiple(qm, QUEUE_NUMBER_MIN=1000, QUEUE_NUMBER_MAX=1000):
            self.join(Client(), 'Fever')

            response = self.join(self.client, 'Fever')

        self.assertEqual(response.status_code, 503)
        self.assertContains(response, 'All queues are full', status_code=503)
        self.assertEqual(qm.get_queue_count('General Physician'), 1)

    def test_joining_still_works_when_the_channel_layer_is_down(self):
        with mock.patch('core.views.get_channel_layer', side_effect=OSError('redis is down')), \
                self.assertLogs('core.views', level='ERROR'):
            response = self.join(self.client, 'Cough')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(qm.get_queue_count('General Physician'), 1)


class DoctorFlowTests(ViewTestCase):
    def setUp(self):
        super().setUp()
        self.first, self.second = Client(), Client()
        self.join(self.first, 'Chest Pain')
        self.join(self.second, 'Shortness of Breath')
        self.dashboard_url = reverse('doctor_dashboard', kwargs={'specialty': 'Cardiology'})
        self.accept_url = reverse('doctor_accept_patient', kwargs={'specialty': 'Cardiology'})

    def test_dashboard_lists_tickets_in_arrival_order(self):
        page = self.client.get(self.dashboard_url)

        first_ticket = qm.get_queue_number(self.first.session.session_key)
        second_ticket = qm.get_queue_number(self.second.session.session_key)
        self.assertEqual(
            [entry['queue_number'] for entry in page.context['patient_queue']],
            [first_ticket, second_ticket],
        )
        self.assertContains(page, 'Patients in Queue: <strong>2</strong>')
        self.assertContains(page, 'Accept Patient', count=1)

    def test_dashboard_does_not_expose_patient_session_keys(self):
        page = self.client.get(self.dashboard_url)

        self.assertNotContains(page, self.first.session.session_key)
        self.assertNotContains(page, self.second.session.session_key)

    def test_accepting_serves_the_patient_at_the_front(self):
        response = self.client.post(self.accept_url)

        self.assertRedirects(response, self.dashboard_url)
        self.assertFalse(qm.is_in_any_queue(self.first.session.session_key))
        self.assertEqual(qm.get_queue_position('Cardiology', self.second.session.session_key), 1)

    def test_accepted_patient_sees_a_page_without_a_stale_position(self):
        self.client.post(self.accept_url)

        page = self.first.get(reverse('patient_status', kwargs={'specialty': 'Cardiology'}))

        self.assertContains(page, 'You are not waiting in this queue.')
        self.assertNotContains(page, 'Position:')

    def test_get_on_accept_changes_nothing(self):
        response = self.client.get(self.accept_url)

        self.assertRedirects(response, self.dashboard_url)
        self.assertEqual(qm.get_queue_count('Cardiology'), 2)

    def test_accepting_from_an_empty_queue_is_harmless(self):
        url = reverse('doctor_accept_patient', kwargs={'specialty': 'Neurology'})

        response = self.client.post(url)

        self.assertRedirects(response, reverse('doctor_dashboard', kwargs={'specialty': 'Neurology'}))
        self.assertContains(self.client.get(response.url), 'No patients in queue')


class UnknownSpecialtyTests(ViewTestCase):
    def test_unknown_specialty_is_a_404(self):
        for name in ('patient_status', 'doctor_dashboard', 'doctor_accept_patient'):
            url = reverse(name, kwargs={'specialty': 'Dentistry'})
            with self.subTest(route=name):
                self.assertEqual(self.client.get(url).status_code, 404)
        url = reverse('doctor_accept_patient', kwargs={'specialty': 'Dentistry'})
        self.assertEqual(self.client.post(url).status_code, 404)


class PharmacyApiTests(ViewTestCase):
    url = '/api/find_pharmacies_dijkstra/'

    def test_missing_coordinates(self):
        for query in ({}, {'lat': '12.97'}, {'lon': '77.59'}):
            with self.subTest(query=query):
                response = self.client.get(self.url, query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {'error': 'Latitude and longitude are required'})

    def test_invalid_coordinates_are_a_client_error(self):
        bad = [('abc', '77.59'), ('12.97', 'nan'), ('inf', '77.59'), ('91', '77.59'), ('12.97', '181')]
        with mock.patch.object(locator, 'find_nearest_pharmacies') as search:
            for lat, lon in bad:
                with self.subTest(lat=lat, lon=lon):
                    response = self.client.get(self.url, {'lat': lat, 'lon': lon})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('error', response.json())
        search.assert_not_called()

    def test_results_are_returned_in_the_order_found(self):
        results = [('Apollo Pharmacy', 120.4), ('Unnamed Pharmacy', 1999.6)]
        with mock.patch.object(locator, 'find_nearest_pharmacies', return_value=results) as search:
            response = self.client.get(self.url, {'lat': '12.9716', 'lon': '77.5946'})

        search.assert_called_once_with(12.9716, 77.5946)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'pharmacies': [
            {'name': 'Apollo Pharmacy', 'vicinity': '120 meters away'},
            {'name': 'Unnamed Pharmacy', 'vicinity': '2000 meters away'},
        ]})

    def test_no_pharmacies(self):
        with mock.patch.object(locator, 'find_nearest_pharmacies', return_value=[]):
            response = self.client.get(self.url, {'lat': '12.9716', 'lon': '77.5946'})

        self.assertEqual(response.json(), {'pharmacies': []})

    def test_location_outside_the_road_network(self):
        error = locator.OutsideServiceArea('This location is outside the area covered.')
        with mock.patch.object(locator, 'find_nearest_pharmacies', side_effect=error):
            response = self.client.get(self.url, {'lat': '28.61', 'lon': '77.21'})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'error': 'This location is outside the area covered.'})

    def test_internal_errors_are_logged_and_not_leaked(self):
        error = RuntimeError('overpass password=hunter2 timed out')
        with mock.patch.object(locator, 'find_nearest_pharmacies', side_effect=error), \
                self.assertLogs('core.views', level='ERROR'):
            response = self.client.get(self.url, {'lat': '12.9716', 'lon': '77.5946'})

        self.assertEqual(response.status_code, 500)
        self.assertNotIn('hunter2', response.content.decode())
