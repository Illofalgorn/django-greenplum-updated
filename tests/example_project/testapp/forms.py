from django import forms

from .models import Orders, Sales, Events


class OrdersForm(forms.ModelForm):
    class Meta:
        model = Orders
        fields = ['order_date', 'amount']
        widgets = {
            'order_date': forms.DateInput(attrs={'type': 'date'}),
        }


class SalesForm(forms.ModelForm):
    class Meta:
        model = Sales
        fields = ['region', 'revenue']


class EventsForm(forms.ModelForm):
    class Meta:
        model = Events
        fields = ['event_date', 'description']
        widgets = {
            'event_date': forms.DateInput(attrs={'type': 'date'}),
            'description': forms.Textarea(attrs={'rows': 3}),
        }
