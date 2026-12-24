import logging
import time

import networkx as nx
import osmnx as ox
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render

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


GRAPH_CACHE = None

def get_graph():
    global GRAPH_CACHE
    if GRAPH_CACHE is None:
        print("--- Caching road network graph for Bengaluru. This will happen only once. ---")
        start_time = time.time()
        GRAPH_CACHE = ox.graph_from_place('Bengaluru, India', network_type='drive')
        print(f"--- Graph cached in {time.time() - start_time:.2f} seconds. ---")
    return GRAPH_CACHE

def dijkstra_locator_view(request):
    return render(request, 'core/dijkstra_locator.html')

PHARMACY_CACHE = None

def find_pharmacies_dijkstra_api(request):
    global PHARMACY_CACHE
    lat_str = request.GET.get('lat')
    lon_str = request.GET.get('lon')

    if not lat_str or not lon_str:
        return JsonResponse({'error': 'Latitude and longitude are required'}, status=400)

    try:
        user_point = (float(lat_str), float(lon_str))
        G = get_graph()
        
        if PHARMACY_CACHE is None:
            print("--- Caching all pharmacies in Bengaluru. This happens once. ---")
            start_time = time.time()
            
            nodes_data = list(G.nodes(data=True))
            lats = [data['y'] for _, data in nodes_data]
            lons = [data['x'] for _, data in nodes_data]
            
            north, south = max(lats), min(lats)
            east, west = max(lons), min(lons)
            
            tags = {"amenity": "pharmacy"}
            gdf = ox.features_from_bbox((north, south, east, west), tags)
            gdf = gdf[gdf.geom_type == 'Point']
            
            PHARMACY_CACHE = gdf
            print(f"--- Cached {len(gdf)} pharmacies in {time.time() - start_time:.2f} seconds. ---")
        
        gdf = PHARMACY_CACHE
        
        if gdf.empty:
            return JsonResponse({'pharmacies': []})
        
        user_node = ox.nearest_nodes(G, user_point[1], user_point[0])
        
        results = []
        for idx, row in gdf.iterrows():
            try:
                pharmacy_node = ox.nearest_nodes(G, row.geometry.x, row.geometry.y)
                
                distance = nx.dijkstra_path_length(
                    G, 
                    source=user_node, 
                    target=pharmacy_node, 
                    weight='length'
                )
                
                name = row.get('name', 'Unnamed Pharmacy')
                if not isinstance(name, str):
                    name = 'Unnamed Pharmacy'
                    
                results.append({
                    'name': name,
                    'vicinity': f"{distance:.0f} meters away",
                    'distance_numeric': distance
                })
            except (nx.NetworkXNoPath, KeyError, Exception):
                continue
        
        sorted_results = sorted(results, key=lambda p: p['distance_numeric'])
        final_results = [{'name': r['name'], 'vicinity': r['vicinity']} for r in sorted_results[:5]]
        
        return JsonResponse({'pharmacies': final_results})

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': f"An internal error occurred: {str(e)}"}, status=500)
