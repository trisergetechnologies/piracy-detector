"use client";

import Pagination from "@mui/material/Pagination";

export default function Pager({
  page,
  totalPages,
  onChange,
}: {
  page: number;
  totalPages: number;
  onChange: (page: number) => void;
}) {
  if (totalPages <= 1) return null;
  return (
    <div className="flex justify-center pt-4">
      <Pagination
        count={totalPages}
        page={page}
        onChange={(_, next) => onChange(next)}
        color="primary"
        shape="rounded"
      />
    </div>
  );
}
