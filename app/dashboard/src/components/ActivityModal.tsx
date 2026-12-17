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
  Spinner,
  Tab,
  Table,
  TableContainer,
  TabList,
  TabPanel,
  TabPanels,
  Tabs,
  Tbody,
  Td,
  Text,
  Th,
  Thead,
  Tooltip,
  Tr,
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
export type UserActivity = {
  enabled: boolean;
  days: number;
  nodes: Record<string, string>;
  traffic: TrafficRow[];
  sites: SiteRow[];
  ips: IpRow[];
  clients: ClientRow[];
};

const RANGES = [6, 24, 72, 96];

// times come from the server in UTC without a zone; show them in the browser's time
const localTime = (value: string) =>
  dayjs.utc(value.replace(" ", "T")).local().format("MM/DD HH:mm");

const Cell: FC<{ children: ReactNode; ltr?: boolean }> = ({
  children,
  ltr,
}) => (
  <Td
    px={2}
    py={1.5}
    fontSize="xs"
    whiteSpace="nowrap"
    dir={ltr ? "ltr" : undefined}
  >
    {children}
  </Td>
);

const Head: FC<{ children: ReactNode }> = ({ children }) => (
  <Th px={2} py={2} fontSize="2xs">
    {children}
  </Th>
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

  const onClose = () => {
    useDashboard.setState({ activityUser: null });
    setData(null);
    setSearch("");
  };

  useEffect(() => {
    if (!user) return;
    setLoading(true);
    setError(false);
    fetch(`/user/${user.username}/activity`, {
      query: { start: dayjs().subtract(hours, "hour").toISOString() },
    })
      .then((result: UserActivity) => setData(result))
      .catch(() => setError(true))
      .finally(() => setLoading(false));
  }, [user, hours]);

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

  return (
    <Modal isOpen={!!user} onClose={onClose} size="3xl" scrollBehavior="inside">
      <ModalOverlay bg="blackAlpha.300" backdropFilter="blur(10px)" />
      <ModalContent mx="3">
        <ModalHeader pt={6}>
          <HStack gap={2}>
            <Icon color="primary">
              <ActivityIcon color="white" />
            </Icon>
            <Text fontWeight="semibold" fontSize="lg">
              {t("activity.title")}
              {user ? `: ${user.username}` : ""}
            </Text>
          </HStack>
        </ModalHeader>
        <ModalCloseButton mt={3} />
        <ModalBody pb={6}>
          <HStack justifyContent="space-between" mb={3} flexWrap="wrap" gap={2}>
            <Select
              size="sm"
              w="auto"
              value={hours}
              onChange={(e) => setHours(Number(e.target.value))}
            >
              {RANGES.map((value) => (
                <option key={value} value={value}>
                  {t(`activity.range.${value}`)}
                </option>
              ))}
            </Select>
            {loading && <Spinner size="sm" />}
          </HStack>
          {error && <Empty text={String(t("activity.error"))} />}
          {data && !data.enabled && <Empty text={String(t("activity.disabled"))} />}
          {data && data.enabled && (
            <Tabs size="sm" variant="enclosed" isLazy>
              <TabList flexWrap="wrap">
                <Tab>{t("activity.traffic")}</Tab>
                <Tab>
                  {t("activity.sites")} ({data.sites.length})
                </Tab>
                <Tab>
                  {t("activity.ips")} ({new Set(data.ips.map((i) => i.ip)).size})
                </Tab>
                <Tab>
                  {t("activity.apps")} ({data.clients.length})
                </Tab>
              </TabList>
              <TabPanels>
                <TabPanel px={0}>
                  <VStack alignItems="stretch" gap={2}>
                    <HStack flexWrap="wrap" gap={2}>
                      <Badge colorScheme="green" px={2} py={1}>
                        ↑ {t("activity.upload")}: {formatBytes(totalUp)}
                      </Badge>
                      <Badge colorScheme="blue" px={2} py={1}>
                        ↓ {t("activity.download")}: {formatBytes(totalDown)}
                      </Badge>
                      {byNode.map(([id, v]) => (
                        <Badge key={id} px={2} py={1}>
                          {nodeName(id)}: ↑ {formatBytes(v.up)} ↓{" "}
                          {formatBytes(v.down)}
                        </Badge>
                      ))}
                    </HStack>
                    <Text fontSize="xs" color="gray.500">
                      {t("activity.realTraffic")}
                    </Text>
                    {hourly.length === 0 ? (
                      <Empty text={String(t("activity.nothing"))} />
                    ) : (
                      <TableContainer>
                        <Table size="sm">
                          <Thead>
                            <Tr>
                              <Head>{t("activity.time")}</Head>
                              <Head>↑ {t("activity.upload")}</Head>
                              <Head>↓ {t("activity.download")}</Head>
                              <Head> </Head>
                            </Tr>
                          </Thead>
                          <Tbody>
                            {hourly.map((row) => (
                              <Tr key={row.hour}>
                                <Cell ltr>{localTime(row.hour)}</Cell>
                                <Cell ltr>{formatBytes(row.up)}</Cell>
                                <Cell ltr>{formatBytes(row.down)}</Cell>
                                <Td px={2} py={1.5} w="40%">
                                  <HStack gap={0} h="8px" dir="ltr">
                                    <Box
                                      h="full"
                                      bg="blue.400"
                                      w={`${(row.down / (peak || 1)) * 100}%`}
                                    />
                                    <Box
                                      h="full"
                                      bg="green.400"
                                      w={`${(row.up / (peak || 1)) * 100}%`}
                                    />
                                  </HStack>
                                </Td>
                              </Tr>
                            ))}
                          </Tbody>
                        </Table>
                      </TableContainer>
                    )}
                  </VStack>
                </TabPanel>
                <TabPanel px={0}>
                  {services.length > 0 && (
                    <HStack flexWrap="wrap" gap={2} mb={2}>
                      {services.map(([name, conns]) => (
                        <Badge
                          key={name}
                          px={2}
                          py={1}
                          cursor="pointer"
                          textTransform="none"
                          colorScheme={query && name.toLowerCase().includes(query) ? "primary" : "gray"}
                          onClick={() => setSearch(name.split(" ")[0])}
                        >
                          {name}: {conns}
                        </Badge>
                      ))}
                    </HStack>
                  )}
                  <Input
                    size="sm"
                    mb={2}
                    dir="ltr"
                    placeholder={t("activity.searchSites")}
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                  />
                  {sites.length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    <TableContainer>
                      <Table size="sm">
                        <Thead>
                          <Tr>
                            <Head>{t("activity.site")}</Head>
                            <Head>{t("activity.connections")}</Head>
                            <Head>{t("activity.lastSeen")}</Head>
                            <Head>{t("activity.server")}</Head>
                          </Tr>
                        </Thead>
                        <Tbody>
                          {sites.map((row) => (
                            <Tr key={row.host}>
                              <Cell ltr>
                                {row.host}
                                {row.name && row.name !== row.host && (
                                  <Text as="span" ms={2} color="gray.500">
                                    {row.name}
                                  </Text>
                                )}
                                {row.owner && (
                                  <Text as="span" ms={2} color="primary.400" fontWeight="medium">
                                    {row.owner}
                                  </Text>
                                )}
                              </Cell>
                              <Cell ltr>{row.conns}</Cell>
                              <Cell ltr>{localTime(row.last_hour)}</Cell>
                              <Cell>{row.nodes.map(nodeName).join(", ")}</Cell>
                            </Tr>
                          ))}
                        </Tbody>
                      </Table>
                    </TableContainer>
                  )}
                </TabPanel>
                <TabPanel px={0}>
                  {data.ips.length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    <TableContainer>
                      <Table size="sm">
                        <Thead>
                          <Tr>
                            <Head>IP</Head>
                            <Head>{t("activity.server")}</Head>
                            <Head>{t("activity.firstSeen")}</Head>
                            <Head>{t("activity.lastSeen")}</Head>
                            <Head>{t("activity.connections")}</Head>
                          </Tr>
                        </Thead>
                        <Tbody>
                          {data.ips.map((row) => (
                            <Tr key={`${row.ip}-${row.node_id}`}>
                              <Cell ltr>{row.ip}</Cell>
                              <Cell>{nodeName(row.node_id)}</Cell>
                              <Cell ltr>{localTime(row.first_seen)}</Cell>
                              <Cell ltr>{localTime(row.last_seen)}</Cell>
                              <Cell ltr>{row.conns}</Cell>
                            </Tr>
                          ))}
                        </Tbody>
                      </Table>
                    </TableContainer>
                  )}
                </TabPanel>
                <TabPanel px={0}>
                  <Text fontSize="xs" color="gray.500" mb={2}>
                    {t("activity.appsHint")}
                  </Text>
                  {data.clients.length === 0 ? (
                    <Empty text={String(t("activity.nothing"))} />
                  ) : (
                    <TableContainer>
                      <Table size="sm">
                        <Thead>
                          <Tr>
                            <Head>{t("activity.app")}</Head>
                            <Head>{t("activity.os")}</Head>
                            <Head>IP</Head>
                            <Head>{t("activity.lastSeen")}</Head>
                            <Head>{t("activity.updates")}</Head>
                          </Tr>
                        </Thead>
                        <Tbody>
                          {data.clients.map((row) => (
                            <Tr key={`${row.user_agent}-${row.ip}`}>
                              <Cell ltr>
                                <Tooltip label={row.user_agent} placement="top">
                                  <Text as="span">{row.app || "?"}</Text>
                                </Tooltip>
                              </Cell>
                              <Cell>
                                {row.os ? t(`activity.osName.${row.os}`) : "?"}
                              </Cell>
                              <Cell ltr>{row.ip}</Cell>
                              <Cell ltr>{localTime(row.last_seen)}</Cell>
                              <Cell ltr>{row.count}</Cell>
                            </Tr>
                          ))}
                        </Tbody>
                      </Table>
                    </TableContainer>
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
