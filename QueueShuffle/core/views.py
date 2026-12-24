import logging
import math

from asgiref.sync import async_to_sync, sync_to_async
from channels.layers import get_channel_layer
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render

from . import locator
from .consumers import group_name_for
from .queue_manager import (
    SPECIALTIES,
    SYMPTOM_SPECIALTY,
    QueueNumbersExhausted,
    add_to_queue,
    assign_specialty,
    find_specialty,
    get_patient_status,
    get_queue_snapshot,
    remove_from_queue,
)

logger = logging.getLogger(__name__)


def _require_specialty(specialty):
    if specialty not in SPECIALTIES:
        raise Http404('Unknown specialty')


def home_view(request):
    return render(request, 'core/home.html')


def patient_form_view(request):
    return render(request, 'core/patient_form.html', {'symptoms': list(SYMPTOM_SPECIALTY)})


def patient_submit_view(request):
    if request.method != 'POST':
        return redirect('patient_form')

    if not request.session.session_key:
        request.session.create()
    session_key = request.session.session_key

    # A patient who is already waiting keeps their place, whatever they submit.
    specialty = find_specialty(session_key)
    if specialty is None:
        specialty = assign_specialty(request.POST.getlist('symptoms'))
        try:
            add_to_queue(specialty, session_key)
        except QueueNumbersExhausted:
            context = {
                'symptoms': list(SYMPTOM_SPECIALTY),
                'error': 'All queues are full at the moment. Please try again shortly.',
            }
            return render(request, 'core/patient_form.html', context, status=503)
        broadcast_queue_update(specialty)

    return redirect('patient_status', specialty=specialty)


def patient_status_view(request, specialty):
    _require_specialty(specialty)
    session_key = request.session.session_key

    waiting_for = find_specialty(session_key)
    if waiting_for is not None and waiting_for != specialty:
        return redirect('patient_status', specialty=waiting_for)

    context = get_patient_status(specialty, session_key)
    context['specialty'] = specialty
    context['in_queue'] = waiting_for is not None
    return render(request, 'core/patient_status.html', context)


def doctor_specialty_select_view(request):
    return render(request, 'core/doctor_specialty_select.html', {'specialties': SPECIALTIES})


def doctor_dashboard_view(request, specialty):
    _require_specialty(specialty)
    queue_list = get_queue_snapshot(specialty)
    context = {
        'specialty': specialty,
        'patient_queue': queue_list,
        'queue_count': len(queue_list)
    }
    return render(request, 'core/doctor_dashboard.html', context)


def doctor_accept_patient_view(request, specialty):
    _require_specialty(specialty)
    if request.method == 'POST' and remove_from_queue(specialty) is not None:
        broadcast_queue_update(specialty)
    return redirect('doctor_dashboard', specialty=specialty)


def broadcast_queue_update(specialty):
    """Tell every WebSocket client watching this specialty that the queue changed.

    One group message is sent; each consumer then works out its own patient's
    position, so no patient's session key or position is sent to anyone else.
    The queue itself is already updated, so a channel-layer failure (for
    example Redis being down) is logged rather than turned into an error page.
    """
    try:
        async_to_sync(get_channel_layer().group_send)(
            group_name_for(specialty),
            {'type': 'queue_update'},
        )
    except Exception:
        logger.exception('Could not broadcast the %s queue update', specialty)


def dijkstra_locator_view(request):
    return render(request, 'core/dijkstra_locator.html')


def _parse_coordinate(value, limit):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or abs(number) > limit:
        return None
    return number


async def find_pharmacies_dijkstra_api(request):
    lat_str = request.GET.get('lat')
    lon_str = request.GET.get('lon')

    if not lat_str or not lon_str:
        return JsonResponse({'error': 'Latitude and longitude are required'}, status=400)

    lat = _parse_coordinate(lat_str, 90)
    lon = _parse_coordinate(lon_str, 180)
    if lat is None or lon is None:
        return JsonResponse({'error': 'Latitude and longitude must be valid coordinates'}, status=400)

    try:
        # The first search downloads the road network, which can take minutes.
        # Running it on its own worker thread keeps the queue pages responsive.
        results = await sync_to_async(
            locator.find_nearest_pharmacies, thread_sensitive=False
        )(lat, lon)
    except locator.OutsideServiceArea as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception:
        logger.exception('Pharmacy search failed')
        return JsonResponse(
            {'error': 'The pharmacy search is unavailable right now. Please try again later.'},
            status=500,
        )

    pharmacies = [
        {'name': name, 'vicinity': f"{metres:.0f} meters away"}
        for name, metres in results
    ]
    return JsonResponse({'pharmacies': pharmacies})
