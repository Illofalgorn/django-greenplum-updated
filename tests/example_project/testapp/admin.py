from django.contrib import admin

from .models import Events, Orders, Sales


@admin.register(Orders)
class OrdersAdmin(admin.ModelAdmin):
    list_display = ('id', 'order_date', 'amount')
    list_filter = ('order_date',)


@admin.register(Sales)
class SalesAdmin(admin.ModelAdmin):
    list_display = ('id', 'region', 'revenue')
    list_filter = ('region',)


@admin.register(Events)
class EventsAdmin(admin.ModelAdmin):
    list_display = ('id', 'event_date', 'description')
    list_filter = ('event_date',)
