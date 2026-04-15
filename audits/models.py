from django.db import models

class AuditRecord(models.Model):
    audio_s3_url = models.URLField(unique=True)

    created_at = models.DateTimeField(auto_now_add=True)


class Transcription(models.Model):
    audit = models.ForeignKey(AuditRecord, on_delete=models.CASCADE)

    engine = models.CharField(max_length=20)
    transcript = models.TextField()

    created_at = models.DateTimeField(auto_now_add=True)