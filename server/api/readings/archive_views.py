from contextlib import contextmanager
from datetime import date

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from django.http import HttpResponseRedirect
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, OpenApiTypes, extend_schema
from registry.exceptions import BadGateway
from registry.models import Mesh
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import archive
from .serializers import ArchiveCredentialsSerializer, ArchiveManifestSerializer
from .throttling import ArchiveCredentialsThrottle, OwnerRateThrottle

log = structlog.get_logger()

MANIFEST_PARAMS = [
    OpenApiParameter("start", OpenApiTypes.DATE, OpenApiParameter.QUERY, description="Earliest day, as `YYYY-MM-DD`."),
    OpenApiParameter("stop", OpenApiTypes.DATE, OpenApiParameter.QUERY, description="Latest day, as `YYYY-MM-DD`."),
]


def _require_archive_access(request, mesh_id, credentials=False) -> None:
    """Superusers, or the mesh's owner while an operator. Anyone else is told the mesh
    does not exist, as the other readings routes do.

    Answers 404 too where the instance runs no archive (lite), and for credentials
    where the storage has no STS.
    """
    if not (archive.issues_credentials() if credentials else archive.is_enabled()):
        raise NotFound("Not found")
    user = request.user
    if user.is_superuser:
        return
    if not (user.is_operator and Mesh.objects.filter(pk=mesh_id, owner_id=user.id).exists()):
        raise NotFound("Mesh not found")


@contextmanager
def storage():
    try:
        yield
    except (BotoCoreError, ClientError) as e:
        log.warning("archive_storage_failed", error=str(e))
        raise BadGateway("The archive storage could not be reached")


def _day(request, name) -> date | None:
    value = request.query_params.get(name)
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({name: ["Expected a date as YYYY-MM-DD."]})


class ArchiveManifestView(APIView):
    @extend_schema(parameters=MANIFEST_PARAMS, responses=ArchiveManifestSerializer)
    def get(self, request, mesh_id):
        """List the hourly Parquet files archived for a mesh, oldest first.

        Only devices whose archive is switched on are stored, from the moment it
        was switched on, so the list stays empty until one of them reports.
        Available to the mesh's owner while they are an operator, and to
        superusers.

        Args:
            start: Earliest day to include, as `YYYY-MM-DD`. Defaults to the first archived day.
            stop: Latest day to include, as `YYYY-MM-DD`. Defaults to the last archived day.
        """
        _require_archive_access(request, mesh_id)
        start, stop = _day(request, "start"), _day(request, "stop")
        with storage():
            partitions = archive.list_partitions(mesh_id, start, stop)
        body = {"mesh_id": mesh_id, "prefix": archive.mesh_prefix(mesh_id), "partitions": partitions}
        return Response(ArchiveManifestSerializer(body).data)


class ArchiveCredentialsView(APIView):
    throttle_classes = [OwnerRateThrottle, ArchiveCredentialsThrottle]

    @extend_schema(request=None, responses={201: ArchiveCredentialsSerializer})
    def post(self, request, mesh_id):
        """Issue temporary S3 credentials that can read this mesh's archive and nothing else.

        Use them with DuckDB, pandas or any S3 client to query the archive as a
        partitioned dataset. The secret is shown in this response only. The
        credentials cannot be revoked and stay valid until `expires_at`, even if
        the caller loses access to the mesh in the meantime. Requested with an API
        key that expires, they stop working no later than the key, and a key with
        less than 15 minutes left is refused. Available to the mesh's owner while
        they are an operator, and to superusers.
        """
        _require_archive_access(request, mesh_id, credentials=True)
        expires_in = archive.capped_ttl(request.auth)
        if expires_in < archive.MIN_CREDENTIAL_TTL_S:
            raise PermissionDenied("This API key expires in less than 15 minutes. Use another key, or sign in.")
        with storage():
            credentials = archive.issue_credentials(mesh_id, f"owner-{request.user.id}", expires_in)
        log.info(
            "archive_credentials_issued",
            owner_id=str(request.user.id),
            mesh_id=str(mesh_id),
            expires_at=credentials["expires_at"].isoformat(),
        )
        return Response(ArchiveCredentialsSerializer(credentials).data, status=201)


class ArchivePartitionView(APIView):
    @extend_schema(
        responses={
            302: OpenApiResponse(description="Redirect to a temporary download link for the Parquet file."),
            404: OpenApiResponse(description="No such mesh, or nothing archived for that hour."),
        }
    )
    def get(self, request, mesh_id, day, hour):
        """Download one hour of a mesh's archive as a Parquet file.

        Answers with a redirect to a temporary link, valid for the same time as
        issued credentials and never longer than the API key used, that any HTTP
        client can follow. The file does not carry `mesh_id` as a column. Available
        to the mesh's owner while they are an operator, and to superusers.
        """
        _require_archive_access(request, mesh_id)
        if hour > 23:
            raise NotFound("Partition not found")
        try:
            key = archive.partition_key(mesh_id, date.fromisoformat(day), hour)
        except ValueError:
            raise NotFound("Partition not found")
        with storage():
            if not archive.object_exists(key):
                raise NotFound("Partition not found")
            return HttpResponseRedirect(archive.presigned_url(key, archive.capped_ttl(request.auth)))
