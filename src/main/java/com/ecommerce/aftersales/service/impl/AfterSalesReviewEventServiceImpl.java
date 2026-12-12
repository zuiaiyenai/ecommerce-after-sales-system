package com.ecommerce.aftersales.service.impl;

import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.toolkit.IdWorker;
import com.ecommerce.aftersales.entity.AfterSalesEventOutbox;
import com.ecommerce.aftersales.config.TraceContext;
import com.ecommerce.aftersales.entity.AfterSalesTicket;
import com.ecommerce.aftersales.mapper.AfterSalesEventOutboxMapper;
import com.ecommerce.aftersales.service.AiReviewManualHandoffService;
import com.ecommerce.aftersales.service.AgentGatewayMetrics;
import com.ecommerce.aftersales.service.AfterSalesReviewEventService;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.slf4j.MDC;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.jdbc.BadSqlGrammarException;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionTemplate;
import org.springframework.util.StringUtils;

import java.time.LocalDateTime;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

@Slf4j
@Service
@RequiredArgsConstructor
public class AfterSalesReviewEventServiceImpl implements AfterSalesReviewEventService {

    private static final String START_EVENT_TYPE = "after_sales.review.start";
    private static final String RESUME_EVENT_TYPE = "after_sales.review.resume";
    private static final String DEFAULT_TOPIC = "after_sales.review.request";

    private final AfterSalesEventOutboxMapper outboxMapper;
    private final ObjectMapper objectMapper;
    private final KafkaTemplate<String, String> kafkaTemplate;
    private final AiReviewManualHandoffService aiReviewManualHandoffService;
    private final AgentGatewayMetrics metrics;
    private final TransactionTemplate transactions;
    private boolean missingOutboxTableLogged;

    @Value("${app.after-sales.review-events.topic:" + DEFAULT_TOPIC + "}")
    private String reviewRequestTopic;

    @Value("${app.after-sales.review-events.max-retries:5}")
    private int maxRetries;

    @Value("${app.after-sales.review-events.batch-size:20}")
    private int batchSize;

    @Override
    public void enqueueReviewStarted(AfterSalesTicket ticket, Long sessionId) {
        if (ticket == null || !StringUtils.hasText(ticket.getAiReviewRequestId())) {
            throw new IllegalArgumentException("reviewRequestId is required before enqueueing review start");
        }
        enqueue(ticket, sessionId, null, ticket.getAiReviewRequestId(), START_EVENT_TYPE,
                ticket.getEvidenceRevision() == null ? 0 : ticket.getEvidenceRevision());
    }

    @Override
    public void enqueueReviewResumed(
            AfterSalesTicket ticket,
            Long sessionId,
            String message,
            String eventId,
            Integer evidenceRevision
    ) {
        enqueue(ticket, sessionId, message, eventId, RESUME_EVENT_TYPE, evidenceRevision);
    }

    private void enqueue(
            AfterSalesTicket ticket,
            Long sessionId,
            String message,
            String eventId,
            String eventType,
            Integer evidenceRevision
    ) {
        if (ticket == null || ticket.getId() == null) {
            return;
        }
        if (!StringUtils.hasText(ticket.getAiReviewRequestId())) {
            throw new IllegalArgumentException("reviewRequestId is required before enqueueing review event");
        }
        String normalizedEventId = StringUtils.hasText(eventId)
                ? eventId.trim()
                : UUID.randomUUID().toString();
        AfterSalesEventOutbox outbox = new AfterSalesEventOutbox();
        outbox.setId(IdWorker.getId());
        outbox.setEventId(normalizedEventId);
        outbox.setEventType(eventType);
        outbox.setTopic(reviewRequestTopic);
        outbox.setAggregateType("after_sales_ticket");
        outbox.setAggregateId(ticket.getId());
        String traceId = TraceContext.currentOrCreate();
        outbox.setPayload(writePayload(ticket, sessionId, message, normalizedEventId, eventType,
                evidenceRevision == null ? 0 : evidenceRevision, traceId));
        outbox.setStatus("NEW");
        outbox.setRetryCount(0);
        outbox.setNextRetryTime(LocalDateTime.now());
        outboxMapper.insert(outbox);
        log.info(
                "after_sales_outbox event_id={} ticket_id={} transition=enqueued failure_class=none",
                normalizedEventId,
                ticket.getId()
        );
    }

    @Override
    @Scheduled(fixedDelayString = "${app.after-sales.review-events.publish-fixed-delay-ms:3000}")
    @Transactional(propagation = Propagation.NOT_SUPPORTED)
    public void publishPending() {
        List<AfterSalesEventOutbox> events;
        try {
            events = outboxMapper.selectList(
                    new LambdaQueryWrapper<AfterSalesEventOutbox>()
                            .le(AfterSalesEventOutbox::getRetryCount, maxRetries)
                            .and(due -> due.in(AfterSalesEventOutbox::getStatus, List.of("NEW", "FAILED"))
                                    .le(AfterSalesEventOutbox::getNextRetryTime, LocalDateTime.now())
                                    .or().eq(AfterSalesEventOutbox::getStatus, "PUBLISHING")
                                    .apply("next_retry_time <= UTC_TIMESTAMP()"))
                            .orderByAsc(AfterSalesEventOutbox::getCreateTime)
                            .last("limit " + Math.max(1, batchSize))
            );
        } catch (BadSqlGrammarException exception) {
            if (isMissingOutboxTable(exception)) {
                if (!missingOutboxTableLogged) {
                    missingOutboxTableLogged = true;
                    log.warn("after_sales_event_outbox table is missing; skip publishing review events. Apply sql/migrations/20260713_add_after_sales_event_outbox.sql before using async AI review.");
                }
                return;
            }
            throw exception;
        }
        for (AfterSalesEventOutbox event : events) {
            if (Thread.currentThread().isInterrupted()) break;
            publishOne(event);
        }
    }

    void publishOne(AfterSalesEventOutbox event) {
        LocalDateTime lease = transactions.execute(tx -> {
            if (outboxMapper.claim(event.getId(), event.getRetryCount(), LocalDateTime.now()) != 1) {
                return null;
            }
            return outboxMapper.leaseUntil(event.getId());
        });
        if (lease == null) return;

        String previousTraceId = MDC.get(TraceContext.MDC_KEY);
        MDC.put(TraceContext.MDC_KEY, traceIdFromPayload(event.getPayload()));
        try {
            // Do not hold a database connection while waiting for Kafka.
            try {
                kafkaTemplate.send(event.getTopic(), reviewRequestIdFromPayload(event), event.getPayload())
                        .get(125, TimeUnit.SECONDS);
            } catch (TimeoutException pending) {
                // The producer may still deliver this record. Do not retry immediately
                // or transfer the ticket while the delivery outcome is unknown.
                log.warn("after_sales_outbox event_id={} transition=ack_pending", event.getEventId());
                return;
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                return; // Delivery is unknown. Leave the lease for recovery.
            } catch (Exception failure) {
                recordFailure(event, lease, failure);
                return;
            }

            // A database error after a broker acknowledgement is not a send failure.
            event.setStatus("PUBLISHED");
            event.setPublishedTime(LocalDateTime.now());
            event.setNextRetryTime(null);
            event.setLastError(null);
            if (outboxMapper.finish(event, lease) == 1) {
                metrics.recordOutboxPublish("published");
                log.info("after_sales_outbox event_id={} ticket_id={} transition=published failure_class=none",
                        event.getEventId(), event.getAggregateId());
            } else {
                log.warn("after_sales_outbox event_id={} transition=late_ack", event.getEventId());
            }
        } finally {
            if (previousTraceId == null) {
                MDC.remove(TraceContext.MDC_KEY);
            } else {
                MDC.put(TraceContext.MDC_KEY, previousTraceId);
            }
        }
    }

    private void recordFailure(AfterSalesEventOutbox event, LocalDateTime lease, Exception failure) {
        int attempts = event.getRetryCount() + 1;
        boolean exhausted = attempts > maxRetries;
        String reason = shortText(failure.getClass().getSimpleName() + ": " + failure.getMessage(), 500);
        event.setRetryCount(attempts);
        event.setStatus(exhausted ? "DEAD" : "FAILED");
        event.setLastError(reason);
        event.setNextRetryTime(LocalDateTime.now().plusSeconds(Math.min(300, 5L * attempts)));
        Boolean persisted = transactions.execute(tx -> {
            if (exhausted) {
                if (outboxMapper.lockOwned(event.getId(), lease) == null) return false;
                var handoff = aiReviewManualHandoffService.markManualRequired(
                        event.getAggregateId(), reviewRequestIdFromPayload(event),
                        "AI初审事件投递失败，已转人工审核：" + reason, "OUTBOX_DEAD", null, null);
                if (!handoff.applied() && !handoff.idempotentReplay()
                        && !"STATUS_CHANGED".equals(handoff.rejectReason())) {
                    event.setStatus("FAILED");
                    event.setRetryCount(maxRetries);
                }
            }
            if (outboxMapper.finish(event, lease) != 1) {
                tx.setRollbackOnly();
                return false;
            }
            return true;
        });
        if (Boolean.TRUE.equals(persisted)) {
            metrics.recordOutboxPublish(event.getStatus());
            log.warn("after_sales_outbox event_id={} ticket_id={} transition={} retry_count={} failure_class={}",
                    event.getEventId(), event.getAggregateId(), event.getStatus().toLowerCase(),
                    event.getRetryCount(), failure.getClass().getSimpleName());
        }
    }

    private String writePayload(
            AfterSalesTicket ticket,
            Long sessionId,
            String message,
            String eventId,
            String eventType,
            Integer evidenceRevision,
            String traceId
    ) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("event_id", eventId);
        payload.put("trace_id", traceId);
        payload.put("event_type", eventType);
        payload.put("review_request_id", ticket.getAiReviewRequestId());
        payload.put("evidence_revision", evidenceRevision);
        payload.put("ticket_id", String.valueOf(ticket.getId()));
        payload.put("ticket_no", ticket.getTicketNo());
        payload.put("user_id", String.valueOf(ticket.getUserId()));
        payload.put("order_id", String.valueOf(ticket.getOrderId()));
        payload.put("order_no", ticket.getOrderNo());
        if (sessionId != null) {
            payload.put("session_id", String.valueOf(sessionId));
        }
        if (StringUtils.hasText(message)) {
            payload.put("message", message.trim());
        }
        payload.put("created_at", OffsetDateTime.now(ZoneOffset.UTC).format(DateTimeFormatter.ISO_OFFSET_DATE_TIME));
        try {
            return objectMapper.writeValueAsString(payload);
        } catch (JsonProcessingException exception) {
            throw new IllegalStateException("Failed to serialize after-sales review event", exception);
        }
    }

    private String reviewRequestIdFromPayload(AfterSalesEventOutbox event) {
        try {
            String reviewRequestId = objectMapper.readTree(event.getPayload())
                    .path("review_request_id").asText("").trim();
            return StringUtils.hasText(reviewRequestId) ? reviewRequestId : event.getEventId();
        } catch (Exception exception) {
            return event.getEventId();
        }
    }

    private String traceIdFromPayload(String payload) {
        try {
            String traceId = objectMapper.readTree(payload).path("trace_id").asText("");
            return TraceContext.normalizeOrCreate(traceId);
        } catch (Exception exception) {
            log.warn(
                    "after_sales_outbox transition=trace_recovery_failed failure_class={}",
                    exception.getClass().getSimpleName()
            );
            return TraceContext.newTraceId();
        }
    }

    private String shortText(String value, int limit) {
        if (!StringUtils.hasText(value)) {
            return "";
        }
        return value.length() <= limit ? value : value.substring(0, limit);
    }

    private boolean isMissingOutboxTable(BadSqlGrammarException exception) {
        Throwable cause = exception.getMostSpecificCause();
        String message = cause == null ? exception.getMessage() : cause.getMessage();
        return message != null && message.contains("after_sales_event_outbox") && message.toLowerCase().contains("doesn't exist");
    }
}
