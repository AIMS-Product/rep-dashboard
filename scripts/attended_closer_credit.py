"""Apply verified Mike-to-closer handoffs to accepted appointment rows."""

from datetime import datetime, timezone
import re


MIKE = 'user_uejgN1o5EdlrJdzJj25aIwkFAVOCMspPCjJwd4jiRcY'
ORGANIZATION = 'orga_Qwbx9tyUrl7Jdjurg9xJ8N6w1MN4PD2NQOgIhd8r7rC'
MIKE_EMAIL = 'mike@vendingpreneurshq.com'
LEAD_OWNER = 'custom.cf_gOfS9pFwext58oberEegLyix8hZzeHrxhCZOVh3P3rd'
BELLA_VP = 'user_1ramZWt0VWCNvVmokoHMMimxJQvIivFjFyvzlnm6wRZ'
BELLA_REPORTING = 'user_htmCZinRpj1TOfp1tPExB4ScSeX1FMSq9v6pAYJFBPx'
REPS = {
    'user_7Bg7rWFuBomUN6IfWKIERuinS0xDpwhu81bOKjE26OZ': frozenset({
        'teja.pampati@vendingpreneurshq.com', 'teja.pampati@modern-amenities.com',
    }),
    BELLA_VP: frozenset({'bella.gregori@vendingpreneurshq.com'}),
    'user_Mt7JjTNTJeEDQurbg0YLPM3NXMbkm20x5aDmA7qj35n': frozenset({'tadgh@vendingpreneurshq.com'}),
    'user_99brLdFeojHZQNgqVKovZSD9pnqNrJvmvIsFkvjyIxR': frozenset({'tyla@vendingpreneurshq.com'}),
    'user_DxnO9h9AtM0TNt2zNbP7tlN5m68OUiKKcE5z9u0NV1H': frozenset({'danny.santolaya@vendingpreneurshq.com'}),
}
# Zoom display names for reps who join without their company Zoom login.
# Christian Hartwell is a closer, never a shadowing rep: he is deliberately absent.
REP_NAMES = {
    'user_7Bg7rWFuBomUN6IfWKIERuinS0xDpwhu81bOKjE26OZ': frozenset({'sreeteja pampati', 'teja pampati'}),
    BELLA_VP: frozenset({'bella gregori'}),
    'user_Mt7JjTNTJeEDQurbg0YLPM3NXMbkm20x5aDmA7qj35n': frozenset({'tadgh murphy'}),
    'user_99brLdFeojHZQNgqVKovZSD9pnqNrJvmvIsFkvjyIxR': frozenset({'tyla housham'}),
    'user_DxnO9h9AtM0TNt2zNbP7tlN5m68OUiKKcE5z9u0NV1H': frozenset({'danny santolaya'}),
}
RECEIPT_PREFIX = 'private/vp-attended-closer/v1'
MEETING_ID = re.compile(r'acti_[A-Za-z0-9]+')
LEAD_ID = re.compile(r'lead_[A-Za-z0-9]+')


def instant(value):
    time = datetime.fromisoformat(value)
    if time.utcoffset() is None:
        raise ValueError('Appointment times must include a time zone')
    return time.astimezone(timezone.utc)


def meeting_binding(meeting):
    if (meeting.get('organization_id') != ORGANIZATION or meeting.get('user_id') != MIKE
            or meeting.get('status') != 'completed' or meeting.get('provider_calendar_type') != 'google'
            or not MEETING_ID.fullmatch(meeting.get('id') or '')
            or not LEAD_ID.fullmatch(meeting.get('lead_id') or '')
            or not meeting.get('provider_calendar_event_id') or not meeting.get('starts_at')
            or not meeting.get('ends_at')):
        return None
    start, end = instant(meeting['starts_at']), instant(meeting['ends_at'])
    if end <= start:
        return None
    return {'meeting_id': meeting['id'], 'lead_id': meeting['lead_id'],
            'calendar_event_id': meeting['provider_calendar_event_id'],
            'starts_at': start.isoformat(), 'ends_at': end.isoformat()}


def receipt_path(meeting_id, phase):
    return f'{RECEIPT_PREFIX}/{phase}/{meeting_id}.json'


def completed_credit(receipt, binding, cutoff):
    if (receipt.get('meeting') != binding or receipt.get('rep_id') not in REPS
            or not receipt.get('completed_at')):
        return False
    return instant(binding['ends_at']) <= instant(receipt['completed_at']) <= cutoff


def reporting_identity(close_owner, roster):
    # Bella receives VP leads in her current Close account. The dashboard roster
    # also recognizes her established reporting account.
    if close_owner == BELLA_VP and BELLA_REPORTING in roster:
        return BELLA_REPORTING
    return close_owner


def apply_attended_closer(scheduled, credits, roster):
    for row in scheduled['rows']:
        credit = credits.get(row['meeting_id'])
        if (credit is None or row.get('status') != 'completed' or row.get('appointment_closer') != MIKE
                or row['lead_id'] != credit['meeting']['lead_id']
                or instant(row['starts_at']) != instant(credit['meeting']['starts_at'])):
            continue
        rep = reporting_identity(credit['rep_id'], roster)
        # A retired rep's accepted call keeps its historical attribution.
        name = roster.get(rep) or credit['rep_name']
        row['original_process_closer'] = row['appointment_closer']
        row['original_process_owner'] = row['owner']
        row['appointment_closer'] = rep
        row['owner'] = name
    return scheduled
