"use client";

import { useEffect, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { getScanResults } from "@/lib/api";
import type { ScanRecord, DetectedVideo } from "@/lib/types";
import VideoCard from "@/components/VideoCard";
import {
  Tabs,
  Tab,
  Chip,
  Skeleton,
  Button,
  Alert,
} from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import GavelIcon from "@mui/icons-material/Gavel";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import GppBadIcon from "@mui/icons-material/GppBad";
import CheckCircleIcon from "@mui/icons-material/CheckCircle";
import Link from "next/link";
import Pager from "@/components/Pager";

export default function ScanResultsPage() {
  const params = useParams();
  const router = useRouter();
  const scanId = params.scanId as string;

  const [scan, setScan] = useState<ScanRecord | null>(null);
  const [videos, setVideos] = useState<DetectedVideo[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [tab, setTab] = useState(0);
  const [page, setPage] = useState(1);
  const [totalPages, setTotalPages] = useState(1);
  const [counts, setCounts] = useState({ ALL: 0, DEFAMATORY: 0, PIRATED: 0 });

  const classification = tab === 1 ? "DEFAMATORY" : tab === 2 ? "PIRATED" : "ALL";

  useEffect(() => {
    if (!scanId) return;
    let cancelled = false;
    setLoading(true);
    setError("");
    getScanResults(scanId, { page, pageSize: 24, classification })
      .then((data) => {
        if (cancelled) return;
        if (data.ok) {
          setScan(data.scan);
          setVideos(data.detected_videos || []);
          setTotalPages(data.total_pages || 1);
          if (data.counts) {
            setCounts({
              ALL: data.counts.ALL || 0,
              DEFAMATORY: data.counts.DEFAMATORY || 0,
              PIRATED: data.counts.PIRATED || 0,
            });
          }
        } else {
          setError("Scan not found");
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err?.response?.data?.error || "Failed to load scan results");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [scanId, page, classification]);

  // Normalize video fields for VideoCard
  const normalizeVideo = (v: any): DetectedVideo => ({
    video_id: v.video_id,
    title: v.title || "",
    url: v.url || `https://www.youtube.com/watch?v=${v.video_id}`,
    channel_title: v.channel_title || "",
    channel_id: v.channel_id || "",
    channel_url:
      v.channel_url || `https://www.youtube.com/channel/${v.channel_id || ""}`,
    published_at: v.published_at || "",
    views: v.views ?? v.view_count ?? 0,
    likes: v.likes ?? v.like_count ?? 0,
    comments: v.comments ?? v.comment_count ?? 0,
    duration: v.duration || v.duration_formatted || "",
    thumbnail_url: v.thumbnail_url || "",
    platform: v.platform || "youtube",
    catalog_match: v.catalog_match || v.heuristic?.catalog_match || null,
    fingerprint_match: v.fingerprint_match || v.score_result?.fingerprint_match || null,
    classification:
      v.classification || v.score_result?.classification || "LEGITIMATE",
    confidence: v.confidence ?? v.score_result?.confidence ?? 0,
    severity: v.severity || v.score_result?.severity || "low",
    reason: v.reason || v.score_result?.reason || "",
    final_score: v.final_score ?? v.score_result?.final_score ?? 0,
    thumbnail_analysis: v.thumbnail_analysis || "",
    sub_scores: v.sub_scores || v.score_result?.sub_scores || {},
  });

  if (loading && !scan) {
    return (
      <div className="space-y-6">
        <Skeleton variant="rounded" height={80} sx={{ borderRadius: 3 }} />
        <Skeleton variant="rounded" height={60} sx={{ borderRadius: 3 }} />
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {[...Array(6)].map((_, i) => (
            <Skeleton
              key={i}
              variant="rounded"
              height={320}
              sx={{ borderRadius: 3 }}
            />
          ))}
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="space-y-4">
        <Button startIcon={<ArrowBackIcon />} onClick={() => router.back()}>
          Back
        </Button>
        <Alert severity="error">{error}</Alert>
      </div>
    );
  }

  const summary = scan?.summary;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex items-center gap-3">
          <Button
            startIcon={<ArrowBackIcon />}
            onClick={() => router.back()}
            size="small"
            variant="outlined"
          >
            Back
          </Button>
          <div>
            <h1 className="text-2xl font-bold tracking-tight">
              {scan?.entity_name}
            </h1>
            <p className="text-sm text-gray-500">
              {scan?.scan_type} scan &middot;{" "}
              {scan?.created_at
                ? new Date(scan.created_at).toLocaleString()
                : ""}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Chip
            label={scan?.entity_type}
            size="small"
            variant="outlined"
          />
          <Chip
            label={scan?.status}
            size="small"
            color={scan?.status === "completed" ? "success" : "warning"}
          />
          <Link href={`/reports?scan_id=${scanId}`}>
            <Button
              variant="outlined"
              size="small"
              startIcon={<GavelIcon />}
            >
              Generate Report
            </Button>
          </Link>
        </div>
      </div>

      {/* Summary cards */}
      {summary && (
        <div className="grid gap-3 sm:grid-cols-4">
          <div className="card flex items-center gap-3 !p-4">
            <CheckCircleIcon className="text-blue-500" />
            <div>
              <p className="text-xs text-gray-500">Analyzed</p>
              <p className="text-lg font-bold">{summary.total_analyzed}</p>
            </div>
          </div>
          <div className="card flex items-center gap-3 !p-4">
            <WarningAmberIcon className="text-red-500" />
            <div>
              <p className="text-xs text-gray-500">Defamatory</p>
              <p className="text-lg font-bold">{summary.defamatory_found}</p>
            </div>
          </div>
          <div className="card flex items-center gap-3 !p-4">
            <GppBadIcon className="text-amber-500" />
            <div>
              <p className="text-xs text-gray-500">Pirated</p>
              <p className="text-lg font-bold">{summary.pirated_found}</p>
            </div>
          </div>
          <div className="card flex items-center gap-3 !p-4">
            <CheckCircleIcon className="text-green-500" />
            <div>
              <p className="text-xs text-gray-500">Legitimate</p>
              <p className="text-lg font-bold">
                {summary.legitimate_filtered}
              </p>
            </div>
          </div>
        </div>
      )}

      {summary?.edtech &&
        (summary.edtech.courses?.length ||
          summary.edtech.official_channel_title ||
          summary.edtech.official_channel_id) && (
          <div className="card space-y-2 !p-4">
            <p className="text-sm font-semibold">What was searched</p>
            <p className="text-xs text-gray-500">
              {summary.catalog_videos
                ? `${summary.catalog_videos} official lectures are the reference. A hit names the lecture it matches.`
                : "No official lecture catalog was available, so hits are keyword leads until a channel is matched."}
              {summary.edtech.official_channel_title || summary.edtech.official_channel_id
                ? ` Reference channel: ${
                    summary.edtech.official_channel_title || summary.edtech.official_channel_id
                  }${summary.edtech.auto_channel ? " (matched from the institution name)" : ""}.`
                : ""}
            </p>
            {!!summary.edtech.courses?.length && (
              <div className="flex flex-wrap gap-2">
                {(summary.edtech.courses ?? []).map((course) => (
                  <Chip key={course} label={course} size="small" variant="outlined" />
                ))}
              </div>
            )}
            {!!summary.edtech.teachers?.length && (
              <p className="text-xs text-gray-500">
                Teachers: {(summary.edtech.teachers ?? []).join(", ")}
              </p>
            )}
          </div>
        )}

      {!!summary?.warnings?.length && (
        <Alert severity="warning">
          {summary.warnings.map((warning) => (
            <div key={warning}>{warning}</div>
          ))}
        </Alert>
      )}

      {/* Tabs */}
      <Tabs
        value={tab}
        onChange={(_, v) => {
          setPage(1);
          setTab(v);
        }}
      >
        <Tab label={`All (${counts.ALL})`} />
        <Tab label={`Defamatory (${counts.DEFAMATORY})`} />
        <Tab label={`Pirated (${counts.PIRATED})`} />
      </Tabs>

      {/* Video grid — one page, not the whole scan */}
      {loading ? (
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {[...Array(6)].map((_, i) => (
            <Skeleton key={i} variant="rounded" height={320} sx={{ borderRadius: 3 }} />
          ))}
        </div>
      ) : videos.length > 0 ? (
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {videos.map((v) => (
            <VideoCard key={`${v.video_id}-${v.scan_id || ""}`} video={normalizeVideo(v)} />
          ))}
        </div>
      ) : (
        <div className="card py-12 text-center text-gray-400">
          No videos found in this category.
        </div>
      )}
      <Pager page={page} totalPages={totalPages} onChange={setPage} />
    </div>
  );
}
