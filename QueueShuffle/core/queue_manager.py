"""In-memory waiting queues, one FIFO queue per medical specialty.

Data structures
---------------
PATIENT_QUEUES     dict: specialty -> collections.deque of session keys.
                   Patients join at the right end and are served from the
                   left end, so each queue is strictly first in, first out.
QUEUE_NUMBERS      dict: session key -> public ticket such as "P-4821".
                   A session has an entry exactly while it is waiting.
_SPECIALTY_OF      dict: session key -> specialty, the reverse index that
                   makes "is this patient already waiting, and where?" O(1).
_NUMBERS_IN_USE    set of tickets currently handed out, for O(1) uniqueness
                   checks when a new random ticket is drawn.

Tickets are random on purpose: the number a patient sees says nothing about
how many people are ahead of them. The order of service is decided only by
the deque.

All state lives in this process and is lost on restart. Every function takes
the module lock, because HTTP views and WebSocket consumers may call in from
different threads.
"""

import random
import threading
from collections import deque

SPECIALTIES = ('Cardiology', 'Neurology', 'General Physician')
DEFAULT_SPECIALTY = 'General Physician'

# Insertion order is the order the symptoms are shown on the patient form.
SYMPTOM_SPECIALTY = {
    'Chest Pain': 'Cardiology',
    'Shortness of Breath': 'Cardiology',
    'Headache': 'Neurology',
    'Dizziness': 'Neurology',
    'Fever': 'General Physician',
    'Cough': 'General Physician',
}

QUEUE_NUMBER_MIN = 1000
QUEUE_NUMBER_MAX = 9999

PATIENT_QUEUES = {specialty: deque() for specialty in SPECIALTIES}
QUEUE_NUMBERS = {}

_SPECIALTY_OF = {}
_NUMBERS_IN_USE = set()
_LOCK = threading.RLock()


class QueueNumbersExhausted(Exception):
    """Every ticket between QUEUE_NUMBER_MIN and QUEUE_NUMBER_MAX is in use."""


def generate_queue_number():
    return f"P-{random.randint(QUEUE_NUMBER_MIN, QUEUE_NUMBER_MAX)}"


def _allocate_queue_number():
    """Draw a random ticket that no waiting patient holds.

    Rejection sampling: expected O(1) draws while the range is mostly free.
    Raises QueueNumbersExhausted instead of looping forever when it is full.
    """
    capacity = QUEUE_NUMBER_MAX - QUEUE_NUMBER_MIN + 1
    if len(_NUMBERS_IN_USE) >= capacity:
        raise QueueNumbersExhausted('all queue numbers are in use')
    queue_number = generate_queue_number()
    while queue_number in _NUMBERS_IN_USE:
        queue_number = generate_queue_number()
    return queue_number


def add_to_queue(specialty, session_key):
    """Append a patient to a specialty queue and return their ticket. O(1).

    A session can wait in one queue at a time: if it is already waiting, its
    existing ticket is returned and nothing changes. Returns None for an
    unknown specialty.
    """
    with _LOCK:
        if session_key in QUEUE_NUMBERS:
            return QUEUE_NUMBERS[session_key]
        queue = PATIENT_QUEUES.get(specialty)
        if queue is None:
            return None
        queue_number = _allocate_queue_number()
        queue.append(session_key)
        QUEUE_NUMBERS[session_key] = queue_number
        _SPECIALTY_OF[session_key] = specialty
        _NUMBERS_IN_USE.add(queue_number)
        return queue_number


def remove_from_queue(specialty):
    """Pop the patient at the front of a queue and free their ticket. O(1).

    Returns the session key that was served, or None if the queue is empty or
    the specialty is unknown.
    """
    with _LOCK:
        queue = PATIENT_QUEUES.get(specialty)
        if not queue:
            return None
        session_key = queue.popleft()
        _NUMBERS_IN_USE.discard(QUEUE_NUMBERS.pop(session_key, None))
        _SPECIALTY_OF.pop(session_key, None)
        return session_key


def get_queue_position(specialty, session_key):
    """Return the 1-based position of a patient, or -1 if not waiting. O(n)."""
    with _LOCK:
        if _SPECIALTY_OF.get(session_key) != specialty:
            return -1
        return PATIENT_QUEUES[specialty].index(session_key) + 1


def get_queue_count(specialty):
    """Return the number of patients waiting for a specialty. O(1)."""
    with _LOCK:
        queue = PATIENT_QUEUES.get(specialty)
        return len(queue) if queue else 0


def get_queue_snapshot(specialty):
    """Return the waiting tickets in service order as a list of dicts. O(n)."""
    with _LOCK:
        queue = PATIENT_QUEUES.get(specialty, ())
        return [
            {'position': index, 'queue_number': QUEUE_NUMBERS[session_key]}
            for index, session_key in enumerate(queue, start=1)
        ]


def get_queue_number(session_key):
    """Return the ticket of a waiting patient, or None. O(1)."""
    with _LOCK:
        return QUEUE_NUMBERS.get(session_key)


def get_patient_status(specialty, session_key):
    """Return position, queue length and ticket in one consistent read. O(n)."""
    with _LOCK:
        return {
            'position': get_queue_position(specialty, session_key),
            'total': get_queue_count(specialty),
            'queue_number': QUEUE_NUMBERS.get(session_key),
        }


def find_specialty(session_key):
    """Return the specialty a patient is waiting for, or None. O(1)."""
    with _LOCK:
        return _SPECIALTY_OF.get(session_key)


def is_in_any_queue(session_key):
    """Return True if the patient is waiting in any queue. O(1)."""
    return find_specialty(session_key) is not None


def reset():
    """Empty every queue and free every ticket. Used by the tests."""
    with _LOCK:
        for queue in PATIENT_QUEUES.values():
            queue.clear()
        QUEUE_NUMBERS.clear()
        _SPECIALTY_OF.clear()
        _NUMBERS_IN_USE.clear()


def assign_specialty(symptoms):
    """Route a list of symptoms to a specialty.

    The first symptom in the list that has a mapping decides; unknown
    symptoms are skipped and an empty or unrecognised list falls back to
    DEFAULT_SPECIALTY. O(k) for k symptoms.
    """
    for symptom in symptoms:
        if symptom in SYMPTOM_SPECIALTY:
            return SYMPTOM_SPECIALTY[symptom]
    return DEFAULT_SPECIALTY
