"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { getHistory } from "@/lib/api";
import type { ScanRecord } from "@/lib/types";
import { DataGrid, GridColDef, GridPaginationModel } from "@mui/x-data-grid";
import { Chip, TextField, Skeleton } from "@mui/material";

const columns: GridColDef[] = [
  {
    field: "entity_name",
    headerName: "Entity",
    flex: 1,
    minWidth: 150,
  },
  {
    field: "entity_type",
    headerName: "Type",
    width: 120,
    renderCell: (p) => (
      <Chip label={p.value} size="small" variant="outlined" />
    ),
  },
  {
    field: "scan_type",
    headerName: "Scan",
    width: 120,
    renderCell: (p) => (
      <Chip
        label={p.value}
        size="small"
        color={
          p.value === "both"
            ? "primary"
            : p.value === "defamatory"
            ? "error"
            : "warning"
        }
        variant="outlined"
      />
    ),
  },
  {
    field: "status",
    headerName: "Status",
    width: 120,
    renderCell: (p) => (
      <Chip
        label={p.value}
        size="small"
        color={p.value === "completed" ? "success" : "warning"}
      />
    ),
  },
  {
    field: "defamatory_found",
    headerName: "Defamatory",
    width: 110,
    type: "number",
    valueGetter: (_, row) => row.summary?.defamatory_found ?? 0,
  },
  {
    field: "pirated_found",
    headerName: "Pirated",
    width: 100,
    type: "number",
    valueGetter: (_, row) => row.summary?.pirated_found ?? 0,
  },
  {
    field: "created_at",
    headerName: "Date",
    width: 180,
    valueFormatter: (value: string) =>
      value ? new Date(value).toLocaleString() : "",
  },
];

export default function HistoryPage() {
  const router = useRouter();
  const [scans, setScans] = useState<ScanRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [total, setTotal] = useState(0);

  useEffect(() => {
    const handle = setTimeout(() => {
      setQuery(search.trim());
      setPage(0);
    }, 300);
    return () => clearTimeout(handle);
  }, [search]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    getHistory({ page: page + 1, pageSize, q: query })
      .then((data) => {
        if (cancelled) return;
        setScans(data.scans || []);
        setTotal(data.total || 0);
      })
      .catch(() => {
        if (!cancelled) setScans([]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [page, pageSize, query]);

  const onPagination = (model: GridPaginationModel) => {
    setPage(model.page);
    setPageSize(model.pageSize);
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight">Scan History</h1>
        <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
          Browse all previous scans
        </p>
      </div>

      <TextField
        placeholder="Search by entity name..."
        size="small"
        value={search}
        onChange={(e) => setSearch(e.target.value)}
        sx={{ maxWidth: 360 }}
        fullWidth
      />

      {loading && scans.length === 0 ? (
        <Skeleton variant="rounded" height={400} sx={{ borderRadius: 3 }} />
      ) : (
        <div className="card !p-0 overflow-hidden">
          <DataGrid
            rows={scans}
            columns={columns}
            getRowId={(row) => row.scan_id}
            loading={loading}
            paginationMode="server"
            rowCount={total}
            paginationModel={{ page, pageSize }}
            onPaginationModelChange={onPagination}
            pageSizeOptions={[10, 25, 50]}
            onRowClick={(p) => router.push(`/scan/${p.id}`)}
            disableRowSelectionOnClick
            autoHeight
            sx={{
              border: "none",
              "& .MuiDataGrid-row": { cursor: "pointer" },
              "& .MuiDataGrid-columnHeaders": {
                backgroundColor: "rgba(0,0,0,0.02)",
              },
            }}
          />
        </div>
      )}
    </div>
  );
}
