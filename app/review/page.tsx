import { PageHeader } from "@/components/panel"
import { ReviewQueue } from "@/components/review-queue"
import { emails } from "@/lib/mock-data"

const pending = emails.filter((e) => e.current_stage === "human_pending")

export default function ReviewPage() {
  return (
    <div className="mx-auto max-w-7xl">
      <PageHeader
        title="Review Queue"
        description="Drafts on sensitive labels (JOB, HR, CLIENT, INVOICE, INTERNSHIP) pause at the human checkpoint. Approve, edit, or reject before Agent 4 runs its final policy check."
      />
      <ReviewQueue initial={pending} />
    </div>
  )
}
