package com.ecommerce.aftersales.mapper;

import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import com.ecommerce.aftersales.entity.AfterSalesEventOutbox;
import org.apache.ibatis.annotations.Param;
import org.apache.ibatis.annotations.Select;
import org.apache.ibatis.annotations.Update;

import java.time.LocalDateTime;

public interface AfterSalesEventOutboxMapper extends BaseMapper<AfterSalesEventOutbox> {

    // Only PUBLISHING uses next_retry_time as a UTC lease. Reclaiming requires
    // the previous deadline to have elapsed, so each lease is strictly newer.
    @Update("""
            UPDATE after_sales_event_outbox
            SET status = 'PUBLISHING', next_retry_time = TIMESTAMPADD(SECOND, 210, UTC_TIMESTAMP())
            WHERE id = #{id} AND retry_count = #{retries}
              AND ((status IN ('NEW', 'FAILED') AND next_retry_time <= #{now})
                OR (status = 'PUBLISHING' AND next_retry_time <= UTC_TIMESTAMP()))
            """)
    int claim(@Param("id") Long id, @Param("retries") int retries, @Param("now") LocalDateTime now);

    @Select("""
            SELECT next_retry_time FROM after_sales_event_outbox
            WHERE id = #{id} AND status = 'PUBLISHING' AND next_retry_time > UTC_TIMESTAMP()
            """)
    LocalDateTime leaseUntil(@Param("id") Long id);

    @Select("""
            SELECT id FROM after_sales_event_outbox
            WHERE id = #{id} AND status = 'PUBLISHING'
              AND next_retry_time = #{lease} AND next_retry_time > UTC_TIMESTAMP()
            FOR UPDATE
            """)
    Long lockOwned(@Param("id") Long id, @Param("lease") LocalDateTime lease);

    @Update("""
            UPDATE after_sales_event_outbox
            SET status = #{event.status}, retry_count = #{event.retryCount},
                published_time = #{event.publishedTime}, last_error = #{event.lastError},
                next_retry_time = #{event.nextRetryTime}
            WHERE id = #{event.id} AND status = 'PUBLISHING'
              AND next_retry_time = #{lease} AND next_retry_time > UTC_TIMESTAMP()
            """)
    int finish(@Param("event") AfterSalesEventOutbox event, @Param("lease") LocalDateTime lease);
}
