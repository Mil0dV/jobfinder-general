package dev.milo.jobfinder.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.SwipeToDismissBox
import androidx.compose.material3.SwipeToDismissBoxValue
import androidx.compose.material3.rememberSwipeToDismissBoxState
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.key
import kotlinx.coroutines.delay
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import dev.milo.jobfinder.AppViewModel
import dev.milo.jobfinder.data.Reply
import dev.milo.jobfinder.data.ReplyStatus

/**
 * What the companies said back. Invitations first — that's the thing worth
 * opening the app for — then anything the classifier wasn't sure about, then the
 * settled outcomes.
 */
@Composable
fun RepliesScreen(
    vm: AppViewModel,
    onOpenUrl: (String) -> Unit,
    onOpenInGmail: (String) -> Unit,
) {
    val replies = vm.replies
    Box(Modifier.fillMaxSize().background(Term.bg)) {
        RepliesList(vm, replies, onOpenUrl, onOpenInGmail)
        UndoBar(vm, Modifier.align(Alignment.BottomCenter))
    }
}

/** "acknowledged · undo" for a few seconds after a swipe. */
@Composable
private fun UndoBar(vm: AppViewModel, modifier: Modifier) {
    val dismissed = vm.lastDismissed ?: return
    // Restarts on every new swipe, so the window is per reply.
    LaunchedEffect(dismissed.id) {
        delay(UNDO_MS)
        vm.clearUndo()
    }
    Row(
        modifier = modifier
            .fillMaxWidth()
            .background(Term.dim.copy(alpha = 0.25f))
            .padding(horizontal = 20.dp, vertical = 14.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        TermText("✓ acknowledged: ${dismissed.label}".take(40), color = Term.fg, fontSize = 12.sp)
        WordButton("undo", color = Term.yellow) { vm.undoDismiss() }
    }
}

private const val UNDO_MS = 4000L

@Composable
private fun RepliesList(
    vm: AppViewModel,
    replies: List<Reply>,
    onOpenUrl: (String) -> Unit,
    onOpenInGmail: (String) -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(Term.bg)
            .verticalScroll(rememberScrollState())
            .padding(20.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            TermText("✉ Replies", bold = true)
            WordButton("scan now", color = Term.cyan) { vm.scanInboxNow() }
        }
        vm.inboxStatus?.let {
            Spacer(Modifier.height(6.dp))
            TermText(it, color = Term.dim, fontSize = 11.sp)
        }
        Spacer(Modifier.height(20.dp))

        if (replies.isEmpty()) {
            TermText(
                "Nothing yet. The inbox is scanned hourly in the background,",
                color = Term.dim, fontSize = 12.sp,
            )
            TermText(
                "and replies to jobs you marked applied show up here.",
                color = Term.dim, fontSize = 12.sp,
            )
            return@Column
        }

        val invites = replies.filter { it.isInvite }
        val todo = replies.filter { it.needsAction }
        val unsure = replies.filter { !it.isActionable && it.needsReview }
        val settled = replies.filter { !it.isActionable && !it.needsReview }

        val dismiss = vm::dismissReply
        Section("Invitations", invites, Term.green, onOpenUrl, onOpenInGmail, dismiss)
        Section("Waiting on you", todo, Term.magenta, onOpenUrl, onOpenInGmail, dismiss)
        Section("Not sure — worth a look", unsure, Term.yellow, onOpenUrl, onOpenInGmail, dismiss)
        Section("Closed", settled, Term.dim, onOpenUrl, onOpenInGmail, dismiss)
        TermText("swipe a reply away to acknowledge it", color = Term.dim, fontSize = 10.sp)
        Spacer(Modifier.height(72.dp)) // clear of the undo bar
    }
}

@Composable
private fun Section(
    title: String,
    replies: List<Reply>,
    color: Color,
    onOpenUrl: (String) -> Unit,
    onOpenInGmail: (String) -> Unit,
    onDismiss: (Reply) -> Unit,
) {
    if (replies.isEmpty()) return
    TermText("── $title (${replies.size})", color = color, bold = true, fontSize = 12.sp)
    Spacer(Modifier.height(8.dp))
    replies.forEach { reply ->
        key(reply.id) { SwipeableReply(reply, onOpenUrl, onOpenInGmail, onDismiss) }
    }
    Spacer(Modifier.height(24.dp))
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun SwipeableReply(
    reply: Reply,
    onOpenUrl: (String) -> Unit,
    onOpenInGmail: (String) -> Unit,
    onDismiss: (Reply) -> Unit,
) {
    val state = rememberSwipeToDismissBoxState(
        confirmValueChange = { value ->
            if (value == SwipeToDismissBoxValue.Settled) false else {
                onDismiss(reply)
                true
            }
        },
    )
    SwipeToDismissBox(
        state = state,
        backgroundContent = {
            Row(
                modifier = Modifier.fillMaxSize().padding(horizontal = 12.dp),
                horizontalArrangement = if (state.dismissDirection == SwipeToDismissBoxValue.StartToEnd)
                    Arrangement.Start else Arrangement.End,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                TermText("✓ ack", color = Term.green, fontSize = 12.sp)
            }
        },
    ) {
        // Opaque, so the swipe background only shows once the row moves.
        Box(Modifier.background(Term.bg)) { ReplyRow(reply, onOpenUrl, onOpenInGmail) }
    }
}

@Composable
private fun ReplyRow(
    reply: Reply,
    onOpenUrl: (String) -> Unit,
    onOpenInGmail: (String) -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clickable { onOpenUrl(reply.threadUrl) }
            .padding(vertical = 8.dp),
    ) {
        Row {
            TermText(badge(reply.status), color = statusColor(reply.status), fontSize = 12.sp)
            TermText(" ${reply.label}", bold = true, fontSize = 13.sp)
        }
        TermText(reply.subject, color = Term.fg, fontSize = 12.sp)
        val meta = buildString {
            append(reply.ts)
            append(" · ")
            append(reply.from)
            if (reply.key.isBlank()) append(" · unmatched")
            if (reply.classifiedBy == "heuristic") append(" · unverified")
        }
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            TermText(meta, color = Term.dim, fontSize = 10.sp, modifier = Modifier.weight(1f))
            WordButton("gmail app", color = Term.cyan) { onOpenInGmail(reply.threadUrl) }
        }
    }
}

private fun badge(status: String): String = when (status) {
    ReplyStatus.INVITED -> "[invite]"
    ReplyStatus.ACTION_NEEDED -> "[todo]"
    ReplyStatus.REJECTED -> "[no]"
    ReplyStatus.ACKNOWLEDGED -> "[ack]"
    else -> "[·]"
}

private fun statusColor(status: String): Color = when (status) {
    ReplyStatus.INVITED -> Term.green
    ReplyStatus.ACTION_NEEDED -> Term.magenta
    ReplyStatus.REJECTED -> Term.red
    ReplyStatus.ACKNOWLEDGED -> Term.cyan
    else -> Term.dim
}
