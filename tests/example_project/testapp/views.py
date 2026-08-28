"""
Simple web interface to exercise CRUD operations against Greenplum.

Every model in ``testapp`` is routed to the ``gp`` (Greenplum) database by
``TestAppRouter``, so browsing these pages and creating/deleting rows lets you
verify data reads and writes against a live Greenplum instance from the
browser, without touching the shell.
"""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render

from .forms import EventsForm, OrdersForm, SalesForm
from .models import Events, Orders, Sales

# Registry of the models exposed through the demo UI.  ``columns`` lists the
# concrete fields shown in the table view (besides the primary key).
MODELS = {
    'orders': {
        'model': Orders,
        'form': OrdersForm,
        'label': 'Orders',
        'description': 'Range-partitioned by order_date (monthly).',
        'columns': ['order_date', 'amount'],
    },
    'sales': {
        'model': Sales,
        'form': SalesForm,
        'label': 'Sales',
        'description': 'List-partitioned by region.',
        'columns': ['region', 'revenue'],
    },
    'events': {
        'model': Events,
        'form': EventsForm,
        'label': 'Events',
        'description': 'Range-partitioned by event_date (named yearly parts).',
        'columns': ['event_date', 'description'],
    },
}


def _get_entry(key):
    entry = MODELS.get(key)
    if entry is None:
        from django.http import Http404
        raise Http404('Unknown model %r' % key)
    return entry


def index(request):
    """Dashboard listing every model and its current row count in Greenplum."""
    cards = []
    for key, entry in MODELS.items():
        try:
            count = entry['model'].objects.count()
        except Exception as exc:  # pragma: no cover - surfaced in the UI
            count = 'error: %s' % exc
        cards.append({
            'key': key,
            'label': entry['label'],
            'description': entry['description'],
            'count': count,
        })
    return render(request, 'testapp/index.html', {'cards': cards})


def model_list(request, key):
    """List every row of *key* and provide a form to create a new one."""
    entry = _get_entry(key)
    model = entry['model']

    if request.method == 'POST':
        form = entry['form'](request.POST)
        if form.is_valid():
            obj = form.save()
            messages.success(
                request, '%s #%s created in Greenplum.' % (entry['label'], obj.pk)
            )
            return redirect('testapp:model_list', key=key)
    else:
        form = entry['form']()

    columns = entry['columns']
    rows = []
    for obj in model.objects.all().order_by('pk'):
        rows.append({
            'pk': obj.pk,
            'values': [getattr(obj, col) for col in columns],
        })

    context = {
        'key': key,
        'label': entry['label'],
        'description': entry['description'],
        'columns': columns,
        'rows': rows,
        'form': form,
    }
    return render(request, 'testapp/model_list.html', context)


def model_delete(request, key, pk):
    """Delete a single row of *key* (POST only)."""
    entry = _get_entry(key)
    if request.method != 'POST':
        return redirect('testapp:model_list', key=key)
    obj = get_object_or_404(entry['model'], pk=pk)
    obj.delete()
    messages.success(request, '%s #%s deleted from Greenplum.' % (entry['label'], pk))
    return redirect('testapp:model_list', key=key)
