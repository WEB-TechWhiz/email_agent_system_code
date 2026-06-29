import { PageHeader } from "@/components/panel"
import { InboxView } from "@/components/inbox-view"
import { emails } from "@/lib/mock-data"

export default function InboxPage() {
  return (
    <div className="mx-auto max-w-7xl">
      <PageHeader
        title="Processed Mail"
        description="Every email that has entered the pipeline, with its classification, route, draft, and full audit trail. Click a row to expand."
      />
      <InboxView data={emails} />
    </div>
  )
}
