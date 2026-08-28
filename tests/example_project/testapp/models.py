from django.db import models

from django_greenplum.partition import RangePartition, ListPartition



class Orders(models.Model):
    """Example: automatic monthly range partitioning by order date."""

    order_date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)

    greenplum_partition = RangePartition(
        column='order_date',
        start='2020-01-01',
        end='2026-01-01',
        every='1 month', default_partition='fall_back'
    )

    class Meta:
        app_label = 'testapp'


class Sales(models.Model):
    """Example: list partitioning by region."""

    region = models.CharField(max_length=20)
    revenue = models.DecimalField(max_digits=14, decimal_places=2)

    greenplum_partition = ListPartition(
        column='region',
        partitions=[
            ('north', ['north', 'northeast']),
            ('south', ['south', 'southeast']),
            ('other', ['west', 'east']),
        ],
    )

    class Meta:
        app_label = 'testapp'


class Events(models.Model):
    """Example: manual named range partitions by year."""

    event_date = models.DateField()
    description = models.TextField()

    greenplum_partition = RangePartition(
        column='event_date',
        partitions=[
            ('p2023', '2023-01-01', '2024-01-01'),
            ('p2024', '2024-01-01', '2025-01-01'),
            ('p2025', '2025-01-01', '2026-01-01'),
        ],
    )

    class Meta:
        app_label = 'testapp'
