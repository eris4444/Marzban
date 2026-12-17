import {
  Badge,
  Box,
  chakra,
  HStack,
  Input,
  Modal,
  ModalBody,
  ModalCloseButton,
  ModalContent,
  ModalHeader,
  ModalOverlay,
  Select,
  SimpleGrid,
  Spinner,
  Tab,
  TabList,
  TabPanel,
  TabPanels,
  Tabs,
  Text,
  VStack,
} from "@chakra-ui/react";
import { GlobeAltIcon } from "@heroicons/react/24/outline";
import { useDashboard } from "contexts/DashboardContext";
import dayjs from "dayjs";
import { FC, ReactNode, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetch } from "service/http";
import { formatBytes } from "utils/formatByte";
import { Icon } from "./Icon";

export const ActivityIcon = chakra(GlobeAltIcon, {
  baseStyle: {
    w: 5,
    h: 5,
  },
});

type TrafficRow = { hour: string; node_id: number; up: number; down: number };
type SiteRow = {
  host: string;
  name: string;
  owner: string;
  conns: number;
  first_hour: string;
  last_hour: string;
  nodes: number[];
};
type IpRow = {
  ip: string;
  node_id: number;
  first_seen: string;
  last_seen: string;
  conns: number;
};
type ClientRow = {
  user_agent: string;
  app: string;
  os: string;
  ip: string;
  first_seen: string;
  last_seen: string;
  count: number;
};
type CallRow = {
  service: string;
  start: string;
  end: string;
  conns: number;
  nodes: number[];
  exact?: boolean;
  kind?: "voice" | "video" | "";
  up?: number;
  down?: number;
};
type NowRow = { service: string; last_seen: string; conns: number };
type UsageRow = { service: string; up: number; down: number; conns: number };
export type UserActivity = {
  enabled: boolean;
  days: number;
  nodes: Record<string, string>;
  traffic: TrafficRow[];
  sites: SiteRow[];
  ips: IpRow[];
  clients: ClientRow[];
  calls: CallRow[];
  now: NowRow[];
  usage: UsageRow[];
  now_minutes: number;
  server_time: string;
};

// hours; 0.5 = the last 30 minutes
const RANGES = [0.5, 1, 3, 6, 24, 72, 96];
const rangeKey = (hours: number) => (hours < 1 ? "30m" : String(hours));

// times come from the server in UTC without a zone; show them in the browser's time
const localTime = (value: string) =>
  dayjs.utc(value.replace(" ", "T")).local().format("MM/DD HH:mm");

// one entry of a list: works on phones too (tables need sideways scrolling there)
const Row: FC<{ children: ReactNode }> = ({ children }) => (
  <Box
    py={2}
    px={1}
    borderBottomWidth="1px"
    borderColor="gray.100"
    _dark={{ borderColor: "gray.700" }}
  >
    {children}
  </Box>
);

// a left-to-right value (address, time, size) inside right-to-left text
const Ltr: FC<{ children: ReactNode; strong?: boolean }> = ({ children, strong }) => (
  <Text
    as="span"
    dir="ltr"
    sx={{ unicodeBidi: "isolate" }}
    wordBreak="break-all"
    fontWeight={strong ? "medium" : undefined}
  >
    {children}
  </Text>
);

const Meta: FC<{ children: ReactNode }> = ({ children }) => (
  <Text fontSize="xs" color="gray.500" mt={0.5}>
    {children}
  </Text>
);

const Empty: FC<{ text: string }> = ({ text }) => (
  <Text fontSize="sm" color="gray.500" py={6} textAlign="center">
    {text}
  </Text>
);

export const ActivityModal: FC = () => {
  const { activityUser: user } = useDashboard();
  const { t } = useTranslation();
  const [hours, setHours] = useState(24);
  const [data, setData] = useState<UserActivity | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const [search, setSearch] = useState("");
  const [tick, setTick] = useState(0);

  const onClose = () => {
    useDashboard.setState({ activityUser: null });
    setData(null);
    setSearch("");
  };

  useEffect(() => {
    if (!user) return;
    if (tick === 0) setLoading(true);
    setError(false);
    fetch(`/user/${user.username}/activity`, {
      query: { start: dayjs().subtract(hours * 60, "minute").toISOString() },
    })
      .then((result: UserActivity) => setData(result))
      .catch(() => setError(true))
      .finally(() => setLoading(false));
  }, [user, hours, tick]);

  // refresh every 30 seconds while open, so "using now" stays current
  useEffect(() => {
    if (!user) return;
    const timer = setInterval(() => setTick((n) => n + 1), 30000);
    return () => clearInterval(timer);
  }, [user]);

  const nodeName = (id: number) =>
    (data && data.nodes[String(id)]) || `#${id}`;

  const hourly = useMemo(() => {
    const byHour = new Map<string, { up: number; down: number }>();
    for (const row of data?.traffic || []) {
      const item = byHour.get(row.hour) || { up: 0, down: 0 };
      item.up += row.up;
      item.down += row.down;
      byHour.set(row.hour, item);
    }
    return Array.from(byHour.entries())
      .map(([hour, v]) => ({ hour, ...v }))
      .sort((a, b) => (a.hour < b.hour ? 1 : -1));
  }, [data]);

  const byNode = useMemo(() => {
    const totals = new Map<number, { up: number; down: number }>();
    for (const row of data?.traffic || []) {
      const item = totals.get(row.node_id) || { up: 0, down: 0 };
      item.up += row.up;
      item.down += row.down;
      totals.set(row.node_id, item);
    }
    return Array.from(totals.entries());
  }, [data]);

  const totalUp = hourly.reduce((sum, row) => sum + row.up, 0);
  const totalDown = hourly.reduce((sum, row) => sum + row.down, 0);
  const peak = hourly.reduce(
    (best, row) => (row.up + row.down > best ? row.up + row.down : best),
    0
  );
  const query = search.trim().toLowerCase();
  const sites = (data?.sites || []).filter(
    (row) =>
      row.host.includes(query) ||
      (row.name || "").includes(query) ||
      (row.owner || "").toLowerCase().includes(query)
  );
  // connections per service, for the summary above the list
  const services = useMemo(() => {
    const totals = new Map<string, number>();
    for (const row of data?.sites || []) {
      if (row.owner) totals.set(row.owner, (totals.get(row.owner) || 0) + row.conns);
    }
    return Array.from(totals.entries()).sort((a, b) => b[1] - a[1]);
  }, [data]);

  const dot = " · ";
  const usageTop = (data?.usage || []).reduce(
    (best, row) => Math.max(best, row.up + row.down),
    0
  );
  const usageTotal = (data?.usage || []).reduce((sum, row) => sum + row.up + row.down, 0);
  const serverNow = data ? dayjs.utc(data.server_time) : dayjs.utc();
  const activeCalls = (data?.calls || []).filter(
    (c) => serverNow.diff(dayjs.utc(c.end), "minute") <= 0
  );
  const callLength = (c: CallRow) => {
    const seconds = Math.max(dayjs.utc(c.end).diff(dayjs.utc(c.start), "second"), 1);
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const sec = seconds % 60;
    const pad = (n: number) => String(n).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(sec)}` : `${m}:${pad(sec)}`;
  };
  const clock = (value: string, withSeconds = false) =>
    dayjs.utc(value).local().format(withSeconds ? "HH:mm:ss" : "HH:mm");

  return (
    <Modal
      isOpen={!!user}
      onClose={onClose}
      size={{ base: "full", md: "3xl" }}
      scrollBehavior="inside"
    >
      <ModalOverlay bg="blackAlpha.300" backdropFilter="blur(10px)" />
      <ModalContent mx={{ base: 0, md: 3 }} borderRadius={{ base: 0, md: "md" }}>
        <ModalHeader pt={{ base: 4, md: 6 }} pb={2} pe={12}>
          <HStack gap={2}>
            <Icon color="primary">
              <ActivityIcon color="white" />
            </Icon>
            <Text fontWeight="semibold" fontSize={{ base: "md", md: "lg" }} wordBreak="break-all">
              {t("activity.title")}
              {user && (
                <>
                  {": "}
                  <Ltr>{user.username}</Ltr>
                </>
              )}
            </Text>
          </HStack>
        </ModalHeader>
        <ModalCloseButton mt={{ base: 1, md: 3 }} />
        <ModalBody pb={6} px={{ base: 3, md: 6 }}>
          <HStack justifyContent="space-between" mb={3} gap={2}>
            <Select
              size="sm"
              w="auto"
              value={hours}
              onChange={(e) => setHours(Number(e.target.value))}
            >
              {RANGES.map((value) => (
                <option key={value} value={value}>
                  {t(`activity.range.${rangeKey(value)}`)}
                </option>
              ))}
            </Select>
            {loading && <Spinner size="sm" />}
          </HStack>
          {error && <Empty text={String(t("activity.error"))} />}
          {data && !data.enabled && <Empty text={String(t("activity.disabled"))} />}
          {data && data.enabled && (
            <Box
              borderWidth="1px"
              borderRadius="lg"
              p={3}
              mb={3}
              borderColor={data.now.length ? "green.300" : "gray.200"}
              _dark={{ borderColor: data.now.length ? "green.600" : "gray.600" }}
            >
              <HStack justifyContent="space-between" mb={data.now.length ? 2 : 0}>
                <HStack gap={2}>
                  <Box
                    w="8px"
                    h="8px"
                    borderRadius="full"
                    bg={data.now.length ? "green.400" : "gray.400"}
                  />
                  <Text fontSize="sm" fontWeight="semibold">
                    {data.now.length
                      ? t("activity.nowUsing", { minutes: data.now_minutes })
                      : t("activity.nowIdle", { minutes: data.now_minutes })}
                  </Text>
                </HStack>
              </HStack>
              {activeCalls.map((c) => (
                <Text key={c.start + c.service} fontSize="sm" color="red.500" fontWeight="semibold" mb={1}>
                  📞 {t("activity.inCall")}{" "}
                  <Ltr>{c.service === "Other app" ? t("activity.otherApp") : c.service}</Ltr>
                </Text>
              ))}
              {data.now.length > 0 && (
                <HStack flexWrap="wrap" gap={1.5}>
                  {data.now.map((row) => (
                    <Badge
                      key={row.service}
                      px={2}
                      py={1}
                      borderRadius="full"
                      textTransform="none"
                      whiteSpace="normal"
                      fontWeight="medium"
                      colorScheme={row.service === "Other" ? "gray" : "green"}
                    >
                      {row.service === "Other" ? t("activity.other") : row.service} · {row.conns}
                    </Badge>
                  ))}
                </HStack>
              )}
            </Box>
          )}
          {data && data.enabled && hours <= 1 && (
            <Text fontSize="xs" color="gray.500" mb={2}>
              {t("activity.hourlyNote")}
            </Text>
          )}
          {data && data.enabled && (
            <Tabs size="sm" variant="soft-rounded" colorScheme="primary" isLazy>
              <TabList
                gap={1}
                overflowX="auto"
                flexWrap="nowrap"
                pb={1}
                sx={{ scrollbarWidth: "none", "&::-webkit-scrollbar": { display: "none" } }}
              >
                <Tab flexShrink={0} whiteSpace="nowrap">
                  {t("activity.traffic")}
                </Tab>
                <Tab flexShrink={0} whiteSpace="nowrap">
                  {t("activity.sites")} ({data.sites.length})
                </Tab>
                <Tab flexShrink={0} whiteSpace="nowrap">
                  {t("activity.calls")} ({data.calls.length})
                </Tab>
                <Tab flexShrink={0} whiteSpace="nowrap">
                  {t("activity.ips")} ({new Set(data.ips.map((i) => i.ip)).size})
                </Tab>
                <Tab flexShrink={0} whiteSpace="nowrap">
                  {t("activity.apps")} ({data.clients.length})
                </Tab>
                <Tab flexShrink={0} whiteSpace="nowrap">
                  {t("activity.usage")}
                </Tab>
              </TabList>
              <TabPanels>
                <TabPanel px={0}>
                  <VStack alignItems="stretch" gap={2}>
                    <SimpleGrid columns={2} gap={2}>
                      <Box borderWidth="1px" borderRadius="md" p={2} borderColor="green.300">
                        <Text fontSize="xs" color="gray.500">
                          ↑ {t("activity.upload")}
                        </Text>
                        <Text fontWeight="semibold" color="green.500">
                          <Ltr>{formatBytes(totalUp)}</Ltr>
                        </Text>
                      </Box>
                      <Box borderWidth="1px" borderRadius="md" p={2} borderColor="blue.300">
                        <Text fontSize="xs" color="gray.500">
                          ↓ {t("activity.download")}
                        </Text>
                        <Text fontWeight="semibold" color="blue.500">
                          <Ltr>{formatBytes(totalDown)}</Ltr>
                        </Text>
                      </Box>
                    </SimpleGrid>
                    {byNode.length > 1 &&
                      byNode.map(([id, v]) => (
                        <Text key={id} fontSize="xs">
                          {nodeName(id)}: ↑ <Ltr>{formatBytes(v.up)}</Ltr> ↓{" "}
                          <Ltr>{formatBytes(v.down)}</Ltr>
                        </Text>
                      ))}
                    <Text fontSize="xs" color="gray.500">
                      {t("activity.realTraffic")}
                    </Text>
                    {hourly.length === 0 ? (
                      <Empty text={String(t("activity.nothing"))} />
                    ) : (
                      <Box>
                        {hourly.map((row) => (
                          <Row key={row.hour}>
                            <HStack justifyContent="space-between" fontSize="xs" gap={2}>
                              <Ltr strong>{localTime(row.hour)}</Ltr>
                              <Text as="span" whiteSpace="nowrap">
                                <Text as="span" color="green.500">
                                  ↑ <Ltr>{formatBytes(row.up)}</Ltr>
                                </Text>
                                {"  "}
                                <Text as="span" color="blue.500" ms={2}>
                                  ↓ <Ltr>{formatBytes(row.down)}</Ltr>
                                </Text>
                              </Text>
                            </HStack>
                            <HStack gap={0} h="6px" mt={1} dir="ltr" bg="gray.100" _dark={{ bg: "gray.700" }} borderRadius="full" overflow="hidden">
                              <Box h="full" bg="blue.400" w={`${(row.down / (peak || 1)) * 100}%`} />
                              <Box h="full" bg="green.400" w={`${(row.up / (peak || 1)) * 100}%`} />
                            </HStack>
                          </Row>
                        ))}
                      </Box>
                    )}
                  </VStack>
                </TabPanel>
                <TabPanel px={0}>
                  {services.length > 0 && (
                    <HStack flexWrap="wrap" gap={1.5} mb={2}>
                      {services.map(([name, conns]) => {
                        const active = !!query && name.toLowerCase().includes(query);
                        return (
                          <Badge
                            key={name}
                            px={2}
                            py={1}
                            borderRadius="full"
                            cursor="pointer"
                            textTransform="none"
                            whiteSpace="normal"
                            fontWeight="medium"
                            variant={active ? "solid" : "subtle"}
                            colorScheme={active ? "primary" : "gray"}
                            onClick={() => setSearch(active ? "" : name.split(" ")[0])}
                          >
                            {name} · {conns}
                          </Badge>
                        );
                      })}
                    </HStack>
                  )}
                  <Input
                    size="sm"
                    mb={1}
                    dir="ltr"
                    borderRadius="md"
                    placeholder={String(t("activity.searchSites"))}
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                  />
                  {sites.length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    sites.map((row) => (
                      <Row key={row.host}>
                        <HStack justifyContent="space-between" alignItems="flex-start" gap={3}>
                          <Box minW={0} flex={1}>
                            {row.owner && (
                              <Text fontSize="xs" fontWeight="semibold" color="primary.500">
                                {row.owner}
                              </Text>
                            )}
                            <Text fontSize="sm">
                              <Ltr strong>{row.host}</Ltr>
                            </Text>
                            {row.name && row.name !== row.host && (
                              <Meta>
                                <Ltr>{row.name}</Ltr>
                              </Meta>
                            )}
                            <Meta>
                              <Ltr>{localTime(row.last_hour)}</Ltr>
                              {dot}
                              {row.nodes.map(nodeName).join(", ")}
                            </Meta>
                          </Box>
                          <Badge borderRadius="full" px={2} flexShrink={0}>
                            {row.conns}
                          </Badge>
                        </HStack>
                      </Row>
                    ))
                  )}
                </TabPanel>
                <TabPanel px={0}>
                  <Text fontSize="xs" color="gray.500" mb={2}>
                    {t("activity.callsHint")}
                  </Text>
                  {data.calls.length === 0 ? (
                    <Empty text={String(t("activity.noCalls"))} />
                  ) : (
                    data.calls.map((c) => (
                      <Row key={c.start + c.service}>
                        <HStack justifyContent="space-between" alignItems="flex-start" gap={3}>
                          <Box minW={0} flex={1}>
                            <HStack gap={2} flexWrap="wrap">
                              <Text fontSize="sm" fontWeight="semibold">
                                {c.kind === "video" ? "🎥" : "📞"}{" "}
                                {c.service === "Other app" ? t("activity.otherApp") : c.service}
                              </Text>
                              {c.kind && (
                                <Badge
                                  borderRadius="full"
                                  px={2}
                                  textTransform="none"
                                  colorScheme={c.kind === "video" ? "purple" : "green"}
                                >
                                  {t(c.kind === "video" ? "activity.video" : "activity.voice")}
                                </Badge>
                              )}
                            </HStack>
                            <Text fontSize="sm" mt={0.5}>
                              <Ltr strong>
                                {dayjs.utc(c.start).local().format("MM/DD")}{" "}
                                {clock(c.start, !!c.exact)} → {clock(c.end, !!c.exact)}
                              </Ltr>
                            </Text>
                            <Meta>
                              {t("activity.duration")}: <Ltr>{c.exact ? "" : "~"}{callLength(c)}</Ltr>
                              {!!(c.up || c.down) && (
                                <>
                                  {dot}↑ <Ltr>{formatBytes(c.up || 0)}</Ltr> ↓ <Ltr>{formatBytes(c.down || 0)}</Ltr>
                                </>
                              )}
                              {dot}
                              {c.nodes.map(nodeName).join(", ")}
                            </Meta>
                          </Box>
                          {activeCalls.includes(c) && (
                            <Badge colorScheme="red" borderRadius="full" px={2} flexShrink={0}>
                              {t("activity.live")}
                            </Badge>
                          )}
                        </HStack>
                      </Row>
                    ))
                  )}
                </TabPanel>
                <TabPanel px={0}>
                  {data.ips.length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    data.ips.map((row) => (
                      <Row key={`${row.ip}-${row.node_id}`}>
                        <HStack justifyContent="space-between" alignItems="flex-start" gap={3}>
                          <Box minW={0} flex={1}>
                            <Text fontSize="sm">
                              <Ltr strong>{row.ip}</Ltr>
                            </Text>
                            <Meta>
                              {nodeName(row.node_id)}
                              {dot}
                              <Ltr>
                                {localTime(row.first_seen)} → {localTime(row.last_seen)}
                              </Ltr>
                            </Meta>
                          </Box>
                          <Badge borderRadius="full" px={2} flexShrink={0}>
                            {row.conns}
                          </Badge>
                        </HStack>
                      </Row>
                    ))
                  )}
                </TabPanel>
                <TabPanel px={0}>
                  <Text fontSize="xs" color="gray.500" mb={2}>
                    {t("activity.appsHint")}
                  </Text>
                  {data.clients.length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    data.clients.map((row) => (
                      <Row key={`${row.user_agent}-${row.ip}`}>
                        <HStack justifyContent="space-between" alignItems="flex-start" gap={3}>
                          <Box minW={0} flex={1}>
                            <HStack gap={2} flexWrap="wrap">
                              <Text fontSize="sm" fontWeight="semibold">
                                {row.app || "?"}
                              </Text>
                              {row.os && (
                                <Badge colorScheme="primary" borderRadius="full" px={2} textTransform="none">
                                  {t(`activity.osName.${row.os}`)}
                                </Badge>
                              )}
                            </HStack>
                            <Meta>
                              {row.ip && (
                                <>
                                  <Ltr>{row.ip}</Ltr>
                                  {dot}
                                </>
                              )}
                              <Ltr>{localTime(row.last_seen)}</Ltr>
                            </Meta>
                            <Meta>
                              <Ltr>{row.user_agent}</Ltr>
                            </Meta>
                          </Box>
                          <Badge borderRadius="full" px={2} flexShrink={0} title={String(t("activity.updates"))}>
                            {row.count}
                          </Badge>
                        </HStack>
                      </Row>
                    ))
                  )}
                </TabPanel>
                <TabPanel px={0}>
                  <Text fontSize="xs" color="gray.500" mb={2}>
                    {t("activity.usageHint")}
                  </Text>
                  {(data.usage || []).length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    data.usage.map((row) => (
                      <Row key={row.service}>
                        <HStack justifyContent="space-between" alignItems="baseline" gap={3}>
                          <Text fontSize="sm" fontWeight="semibold" minW={0} wordBreak="break-all">
                            {row.service === "Other" ? t("activity.other") : row.service}
                          </Text>
                          <Text fontSize="xs" color="gray.500" flexShrink={0}>
                            <Ltr>~{Math.round(((row.up + row.down) / (usageTotal || 1)) * 100)}%</Ltr>
                          </Text>
                        </HStack>
                        <Text fontSize="xs" mt={0.5}>
                          <Text as="span" color="green.500">
                            ↑ <Ltr>{formatBytes(row.up)}</Ltr>
                          </Text>
                          <Text as="span" color="blue.500" ms={3}>
                            ↓ <Ltr>{formatBytes(row.down)}</Ltr>
                          </Text>
                          <Text as="span" color="gray.500" ms={3}>
                            {row.conns} {t("activity.connections")}
                          </Text>
                        </Text>
                        <HStack gap={0} h="6px" mt={1} dir="ltr" bg="gray.100" _dark={{ bg: "gray.700" }} borderRadius="full" overflow="hidden">
                          <Box h="full" bg="blue.400" w={`${(row.down / (usageTop || 1)) * 100}%`} />
                          <Box h="full" bg="green.400" w={`${(row.up / (usageTop || 1)) * 100}%`} />
                        </HStack>
                      </Row>
                    ))
                  )}
                </TabPanel>
              </TabPanels>
            </Tabs>
          )}
        </ModalBody>
      </ModalContent>
    </Modal>
  );
};
