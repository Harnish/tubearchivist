"""
Functionality:
- audit all indexed videos against the filesystem
- remove videos whose media files are missing from the index
- re-add those videos to the download queue as pending
"""

import json
import os
from datetime import datetime

from common.src.env_settings import EnvironmentSettings
from common.src.es_connect import ElasticWrap, IndexPaginate
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    """command framework"""

    help = (
        "Audit indexed videos against the filesystem. "
        "Re-queues any video whose media file is missing."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report missing files without making any changes.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        media_dir = EnvironmentSettings.MEDIA_DIR

        if dry_run:
            self.stdout.write("DRY RUN — no changes will be made\n")

        self.stdout.write("Querying ta_video index ...")
        videos = self._get_all_videos()
        self.stdout.write(f"Found {len(videos)} indexed videos\n")

        missing = [
            v
            for v in videos
            if v.get("media_url")
            and not os.path.exists(
                os.path.join(media_dir, v["media_url"])
            )
        ]

        if not missing:
            self.stdout.write(
                self.style.SUCCESS("All indexed video files are present.")
            )
            return

        self.stdout.write(
            f"\nFound {len(missing)} video(s) with missing files:\n"
        )
        for video in missing:
            self.stdout.write(
                f"  {video['youtube_id']}  {video.get('media_url', 'N/A')}"
            )

        if dry_run:
            return

        self.stdout.write("\nRemoving from index and re-queuing ...\n")
        requeued = 0
        skipped = 0
        errors = 0
        for video in missing:
            youtube_id = video["youtube_id"]
            try:
                if self._is_ignored(youtube_id):
                    self.stdout.write(f"  skipped (ignored): {youtube_id}")
                    skipped += 1
                    continue
                self._remove_from_index(youtube_id)
                self._add_to_download_queue(video)
                self.stdout.write(f"  re-queued: {youtube_id}")
                requeued += 1
            except Exception as err:  # pylint: disable=broad-except
                self.stdout.write(
                    self.style.ERROR(f"  failed {youtube_id}: {err}")
                )
                errors += 1

        summary = f"\nDone. Re-queued {requeued} video(s)."
        if skipped:
            summary += f" Skipped {skipped} ignored video(s)."
        if errors:
            summary += f" {errors} error(s) — check output above."
            self.stdout.write(self.style.WARNING(summary))
        else:
            self.stdout.write(self.style.SUCCESS(summary))

    def _get_all_videos(self) -> list[dict]:
        """fetch every document from ta_video"""
        data = {
            "query": {"match_all": {}},
            "_source": [
                "youtube_id",
                "media_url",
                "title",
                "vid_type",
                "vid_thumb_url",
                "published",
                "date_downloaded",
                "channel.channel_id",
                "channel.channel_name",
                "player.duration_str",
            ],
        }
        return IndexPaginate("ta_video", data).get_results()

    def _is_ignored(self, youtube_id: str) -> bool:
        """return True if the video has an ignore entry in ta_download"""
        response, status_code = ElasticWrap(
            f"ta_download/_doc/{youtube_id}"
        ).get(print_error=False)
        if status_code != 200:
            return False
        return response.get("_source", {}).get("status") == "ignore"

    def _remove_from_index(self, youtube_id: str) -> None:
        """
        Delete the video entry from ta_video plus related subtitles, comments,
        and playlist back-references. The media file is already gone so the
        os.remove() inside delete_media_file() fails silently by design.
        """
        from video.src.index import YoutubeVideo

        YoutubeVideo(youtube_id).delete_media_file()

    def _add_to_download_queue(self, video: dict) -> None:
        """Write a pending ta_download document built from the ta_video data."""
        youtube_id = video["youtube_id"]
        channel = video.get("channel", {})
        channel_id = channel.get("channel_id", "")

        _, status_code = ElasticWrap(
            f"ta_channel/_doc/{channel_id}"
        ).get(print_error=False)
        channel_indexed = status_code == 200

        player = video.get("player") or {}
        entry = {
            "youtube_id": youtube_id,
            "channel_id": channel_id,
            "channel_name": channel.get("channel_name", ""),
            "channel_indexed": channel_indexed,
            "title": video.get("title", ""),
            "vid_type": video.get("vid_type", "videos"),
            "vid_thumb_url": video.get("vid_thumb_url"),
            "published": video.get("published"),
            "duration": player.get("duration_str", "0:00"),
            "timestamp": int(datetime.now().timestamp()),
            "status": "pending",
            "auto_start": False,
        }

        bulk_list = [
            json.dumps(
                {"index": {"_index": "ta_download", "_id": youtube_id}}
            ),
            json.dumps(entry),
            "",
        ]
        ElasticWrap("_bulk").post("\n".join(bulk_list), ndjson=True)

