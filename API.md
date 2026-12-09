# 我去图书馆（traceint）Web 端接口笔记

> 2026-12-09 实测：静态分析 `https://web.traceint.com/web/index.html` 的 JS bundle + 未登录探测。
> 仅只读整理，未做任何预约写操作。

## 1. 基础信息

| 项 | 值 |
|---|---|
| 前端 SPA | `https://web.traceint.com/web/index.html` |
| 后端 host | `https://wechat.v2.traceint.com` |
| GraphQL | `POST /index.php/graphql/` |
| 请求体 | `{"operationName": "...", "query": "...", "variables": {...}}` |
| 认证 | **Cookie**（微信 OAuth 后由服务端下发，`withCredentials: true`） |
| 客户端请求头 | `App-Version: <版本>`，UA 需带 `MicroMessenger` |
| 未登录响应 | `{"errors":[{"msg":"Access Denied!","code":40001}],"data":{"userAuth":null}}` |
| 成功响应 | `{"code":0,"msg":"","data":{...}}` |

登录入口（未登录时）：

```
GET /index.php/index/boot
  → 303 Location: https://open.weixin.qq.com/connect/oauth2/authorize
      ?appid=wx2996d437cd442527
      &redirect_uri=https://wechat.v2.traceint.com/index.php/urlNew/auth.html?r=...
      &scope=snsapi_userinfo
```

结论：**没有账号密码可编程登录的入口，登录态 = 微信 OAuth 后的 Cookie。**
要么抓包复用 Cookie，要么走手机自动化点官方页面（后者脆弱且违规风险更高）。

## 2. 登录 / 绑定（一般用不到，Cookie 方案可跳过）

- `query captcha { captcha { code data } }` — `data` 是 base64 图片，`code` 是本次验证码令牌
- `mutation verifyCaptcha($captcha: String!, $code: String!)`
- `mutation smsCaptcha($mobile: String!, $captcha: String!, $code: String!)`
- `mutation byMobile($schId: Int!, $mobile: String!, $smsCode: String!, $smsVerify: String!, $areaId: Int)`
- `mutation byStudNo($schId: Int!, $studNo: String!, $studName: String!, $areaId: Int)`
- `query getSchConfig($schId: Int!, $extra: Boolean!, $fields: String!)`

## 3. 查询类

### getCurrentUser — 校验 Cookie 是否有效

```graphql
query getCurrentUser {
  userAuth {
    currentUser {
      user_id user_nick user_student_no user_student_name
      user_sch user_sch_id area_name
      user_deny { deny_deadline deny_reason }
      sch { sch_id sch_name }
    }
  }
}
```

### list — 所有场馆 + 实时余量

```graphql
query list {
  userAuth {
    reserve {
      libs(libType: -1) {
        lib_id lib_name lib_floor lib_type is_open lib_comment
        lib_rt {
          seats_total seats_used seats_booking seats_has
          reserve_ttl open_time open_time_str close_time close_time_str advance_booking
        }
      }
    }
  }
}
```

### libRule — 规则（提前几天、开放时间）

```graphql
query libRule($libId: Int!) {
  userAuth {
    reserve {
      libRule(libId: $libId) {
        advance_booking open_time open_time_str close_time close_time_str
        lib_seat_ttl lib_hold_ttl lib_renew_time
      }
    }
  }
}
```

### libLayout — 座位图（含每个座位状态）

```graphql
query libLayout($libId: Int, $libType: Int) {
  userAuth {
    reserve {
      libs(libType: $libType, libId: $libId) {
        lib_layout {
          seats_total seats_booking seats_used max_x max_y
          seats { x y key type name seat_status status }
        }
      }
    }
  }
}
```

### 其他

- `query index($pos: String!, $param: [hash])` — 首页：当前预约、消息、常用座
- `query oftenseat` — 常用座位
- `query reserveseat($libId: Int!, $day: String!)` — 指定日期座位图（积分/goods 场景）

## 4. 预约类

### 预约（⚠️ 前端实际调用的是拼写错误的 `reserueSeat`）

```graphql
mutation reserueSeat($libId: Int!, $seatKey: String!, $captchaCode: String, $captcha: String!) {
  userAuth {
    reserve {
      reserueSeat(libId: $libId, seatKey: $seatKey, captchaCode: $captchaCode, captcha: $captcha)
    }
  }
}
```

`reserveSeat` 同名同参的版本也存在，先试 `reserueSeat`（与官方前端一致）。

**验证码机制（前端逻辑）：**

1. 先以 `captchaCode: ""`, `captcha: ""` 调用
2. 若返回 `code == 1000` → 弹图片验证码
3. 取 `query captcha` 的 `code` 作为 `captcha`，用户输入作为 `captchaCode`，重试

=> 抢座 MVP 可先假设"不触发验证码"；触发时半自动（推送提醒人工输入）。

### 其他

- `mutation reserveCancle($sToken: String!)` — 取消（`sToken` 来自 `index` 查询的 `getSToken`）
- `mutation reserveHold` / `reserveHoldConfirm` / `reserveMarkCancle` — 暂离/保留
- `mutation recordSettingSeat($libId: String!, $seatKey: String!)` — 设默认座

## 5. 对抢座方案的影响

1. **不需要自建服务号**：目标就是 traceint 的 GraphQL，手机端只需收通知 + 偶尔配置。
2. **登录态是唯一门槛**：抓一次微信 OAuth 后的完整 `Cookie`，存加密文件。
3. **Cookie 可能绑定 IP/UA/微信 openid**：先用本机 probe 验证；若换服务器失效，就只能本机/同网段跑。
4. **开抢时间不由接口决定**：`open_time` 是场馆开放时间，次日预约的放号时刻是学校配置，需要人工确认。
5. **验证码只在触发时出现**：不是每次都要，MVP 先做"无验证码路径 + 触发时告警"。

## 6. 待实测确认

- [ ] 抓到的 Cookie 能否在非微信 UA / 非本机 IP 下使用
- [ ] `reserueSeat` 成功/失败返回结构（`code` 语义）
- [ ] `seat_status` / `status` 各枚举值含义
- [ ] 每日放号精确时刻与提前天数（`advance_booking`）
- [ ] 同一账号并发请求是否触发风控（务必低并发）
