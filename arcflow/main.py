import os
import shutil
import argparse
import json
import yaml
import time
import requests
import subprocess
import re
import logging
import math
import sys
import concurrent.futures
from xml.dom.pulldom import parse, START_ELEMENT
from xml.sax.saxutils import escape as xml_escape
from xml.etree import ElementTree as ET
from datetime import datetime, timezone
from asnake.client import ASnakeClient
from multiprocessing.pool import ThreadPool as Pool
from utils.stage_classifications import extract_labels
from services.xml_transform_service import XmlTransformService
from services.agent_service import AgentService
from services.omeka.omeka_service import OmekaService
from services.digital_object_mods_service import DigitalObjectModsService, DIGITAL_OBJECT_URI

base_dir = os.path.abspath((__file__) + "/../../")
error_log_file = os.path.join(base_dir, 'logs/error.log')
os.makedirs(os.path.dirname(error_log_file), mode=0o755, exist_ok=True)
error_log_handler = logging.FileHandler(error_log_file)
error_log_handler.setLevel(logging.CRITICAL)
log_file = os.path.join(base_dir, 'logs/arcflow.log')
os.makedirs(os.path.dirname(log_file), mode=0o755, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(levelname).1s - %(asctime)s - %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%S%z',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(log_file),
        error_log_handler,
    ]
)


class ArcFlow:
    """
    ArcFlow is a class that represents a flow of data from ArchivesSpace
    to ArcLight.
    """


    def __init__(
            self,
            ead_extra_config='',
            force_update=False,
            agents_only=False,
            collections_only=False,
            digital_objects_only=False,
            skip_creator_indexing=False,
            skip_pdf_generation=False,
            repository_id=None,
            skip_deleted_record_processing=False,
            skip_timestamp_update=False,
            skip_resource_processing=False,
            skip_collection_indexing=False,
            dry_run_aspace=False,
        ):
        # check if error_log_file is not empty and log a critical error if it is
        # to avoid keep running ArcFlow with unresolved errors that could lead 
        # to data integrity issues in ArcLight
        if os.path.isfile(error_log_file) and os.path.getsize(error_log_file) > 0:
            logging.error(f'Critical errors occurred in the last ArcFlow run. See {error_log_file} for details, resolve the reported issues to avoid possible data integrity impacts. Once resolved, delete {error_log_file} (or rename it if you want to keep a record of past errors) so ArcFlow can resume normal operation.')
            exit(1)

        self.job_type = 'print_to_pdf_job'
        self.force_update = force_update
        self.agents_only = agents_only
        self.collections_only = collections_only
        self.digital_objects_only = digital_objects_only
        self.skip_creator_indexing = skip_creator_indexing
        self.skip_pdf_generation = skip_pdf_generation
        self.repository_id = repository_id
        self.skip_deleted_record_processing = skip_deleted_record_processing
        self.skip_timestamp_update = skip_timestamp_update
        self.skip_resource_processing = skip_resource_processing
        self.skip_collection_indexing = skip_collection_indexing
        self.dry_run_aspace = dry_run_aspace

        self.log = logging.getLogger('arcflow')
        self.pid = os.getpid()
        self.pid_file_path = os.path.join(base_dir, 'arcflow.pid')
        self.arcflow_state_file_path = os.path.join(base_dir, '.arcflow.state.yml')
        self.arcflow_config_file_path = os.path.join(base_dir, '.arcflow.config.yml')
        if self.is_running():
            self.log.info(f'ArcFlow process previously started still running. Exiting (PID: {self.pid}).')
            exit(0)
        else:
            self.create_pid_file()
        self.start_time = int(time.time())

        # load state from .arcflow.state.yml
        try:
            with open(self.arcflow_state_file_path, 'r') as file:
                config = yaml.safe_load(file) or {}
            try:
                date_fmt = '%Y-%m-%dT%H:%M:%S%z'
                epoch = datetime.fromtimestamp(0, timezone.utc)
                legacy_ts = config.get('last_updated')
                collections_ts_str = config.get('last_updated_collections') or legacy_ts
                creators_ts_str = config.get('last_updated_creators') or legacy_ts
                digital_objects_ts_str = config.get('last_updated_digital_objects') or legacy_ts
                self.last_updated_collections = datetime.strptime(collections_ts_str, date_fmt) if collections_ts_str else epoch
                self.last_updated_creators = datetime.strptime(creators_ts_str, date_fmt) if creators_ts_str else epoch
                self.last_updated_digital_objects = datetime.strptime(digital_objects_ts_str, date_fmt) if digital_objects_ts_str else epoch
            except Exception as e:
                self.log.error(f'Error parsing last_updated date on file .arcflow.state.yml: {e}')
                exit(1)
        except FileNotFoundError:
            if not self.force_update:
                self.log.error('File .arcflow.state.yml not found. Create the file and try again or run with --force-update to recreate EADs from scratch.')
                exit(1)
            else:
                self.last_updated_collections = datetime.fromtimestamp(0, timezone.utc)
                self.last_updated_creators = datetime.fromtimestamp(0, timezone.utc)
                self.last_updated_digital_objects = datetime.fromtimestamp(0, timezone.utc)
        # Use the oldest of the run timestamps so that a repo change
        # is detected regardless of which pipeline last ran.
        self.last_updated_global = min(
            self.last_updated_collections,
            self.last_updated_creators,
            self.last_updated_digital_objects)

        # load configuration from .arcflow.config.yml
        try:
            with open(self.arcflow_config_file_path, 'r') as file:
                config = yaml.safe_load(file) or {}
        except FileNotFoundError:
            self.log.error('File .arcflow.config.yml not found. Create the file.')
            exit(1)
        except yaml.YAMLError as e:
            self.log.error(f'Error parsing .arcflow.config.yml: {e}')
            exit(1)

        self.max_processes = max(4, config.get('processing', {}).get('max_processes', 4))
        self.collection_batch_size = max(100, config.get('indexing', {}).get('collection_batch_size', 100))
        self.creator_batch_size = max(100, config.get('indexing', {}).get('creator_batch_size', 100))
        self.processing_thread_pool = max(1, config.get('indexing', {}).get('processing_thread_pool', 1))
        self.solr_writer_thread_pool = max(1, config.get('indexing', {}).get('solr_writer_thread_pool', 1))
        self.email_from = config.get('email', {}).get('from_address')
        self.email_to = config.get('email', {}).get('to_address')

        try:
            self.arclight_dir = config['arclight']['home_dir']
            self.solr_url = config['arclight']['solr_core']
            self.aspace_solr_url = config['archivesspace']['solr_core']
            if not all(isinstance(value, str) and value.strip()
                    for value in (self.arclight_dir, self.solr_url, self.aspace_solr_url)):
                raise ValueError('Required settings must be non-empty strings.')
        except (KeyError, TypeError, ValueError) as e:
            self.log.error(f'Missing or invalid required settings in .arcflow.config.yml: {e}')
            exit(1)

        if ead_extra_config.strip():
            if not os.path.isfile(ead_extra_config):
                raise FileNotFoundError(f'Specified ead_extra_config not found: {ead_extra_config}')
            self.ead_extra_config = ead_extra_config
        else:
            default_config = f'{self.arclight_dir}/lib/arcuit/traject/ead_extra_config.rb'
            if os.path.isfile(default_config):
                self.ead_extra_config = default_config
                logging.info(f'Using default ead_extra_config: {default_config}')
            else:
                self.ead_extra_config = None
                logging.warning(f'Default ead_extra_config not found at {default_config}. Proceeding without extra config.')

        # Initialize services
        try:
            aspace_config = config['archivesspace']
            self.client = ASnakeClient(
                username=aspace_config['username'],
                password=aspace_config['password'],
                baseurl=aspace_config['baseurl'],
            )
            self.client.authorize()
        except KeyError as e:
            self.log.error(f'Missing required archivesspace config key {e} in .arcflow.config.yml.')
            exit(1)
        except Exception as e:
            self.log.error(f'Error authorizing ASnakeClient: {e}')
            exit(1)

        self.use_archon = config.get('use_archon', 0)
        try:
            self.omeka = OmekaService(
                **config,
                log=self.log,
                asnake_client=self.client,
                dry_run_aspace=self.dry_run_aspace,
            )
        except Exception as e:
            # Omeka is not needed in agents_only or collections_only mode
            if sum([self.agents_only, self.collections_only]) > 0:
                self.log.warning('OmekaClient initialization failed while running in --agents-only or --collections-only mode. Proceeding without OmekaClient.')
            else:
                self.log.error(f'Error initializing OmekaClient: {e}')
                exit(1)

        self.xml_transform = XmlTransformService(client=self.client, log=self.log)
        self.agent_service = AgentService(client=self.client, log=self.log)
        self.digital_object_mods = DigitalObjectModsService(client=self.client, log=self.log)


    def is_running(self):
        """
        Check if the ArcFlow process is already running.
        """
        if os.path.isfile(self.pid_file_path):
            with open(self.pid_file_path, 'r') as file:
                pid = int(file.read().strip())
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                pass
        return False


    def create_pid_file(self):
        """
        Create a PID file to indicate that the ArcFlow process is running.
        """
        with open(self.pid_file_path, 'w') as file:
            file.write(str(self.pid))


    def update_repositories(self):
        """
        Update the repositories.yml file with the latest data from ArchivesSpace.
        """
        repos_file_path = f'{self.arclight_dir}/config/repositories.yml'
        repos = self.client.get('repositories').json()

        if self.force_update:
            update_repos = True
        else:
            self.log.info('Checking for updates on repositories information...')

            update_repos = False
            for repo in repos:
                # python doesn't support Zulu timezone suffixes,
                # converting system_mtime and user_mtime to UTC offset notation
                if (self.last_updated_global <= datetime.strptime(
                        repo['system_mtime'].replace('Z','+0000'),
                        '%Y-%m-%dT%H:%M:%S%z')
                        or self.last_updated_global <= datetime.strptime(
                        repo['user_mtime'].replace('Z','+0000'),
                        '%Y-%m-%dT%H:%M:%S%z')):
                    update_repos = True
                    break

        if update_repos:
            with open(repos_file_path, 'w') as file:
                self.log.info(f'Updating file {repos_file_path}...')
                for repo in repos:
                    if repo['publish']:
                        agent_representation = self.client.get(
                            repo['agent_representation']['ref']).json()

                        contact = agent_representation['agent_contacts'][0]

                        telephones = [
                            f'<div class="al-repository-contact-{x["number_type"]}">{x["number"]}</div>'
                            for x in contact['telephones']
                        ]
                        repo['contact_html'] = telephones
                        if 'email' in contact:
                            repo['contact_html'].append(
                                f'<div class="al-repository-contact-info"><a href="mailto:{contact["email"]}">{contact["email"]}</a></div>'
                            )
                        repo['contact_html'] = ''.join(repo['contact_html'])

                        city_state_zip_country = []
                        for x in ('city', 'region', 'country'):
                            if x in contact:
                                if x == 'region' and 'post_code' in contact:
                                    city_state_zip_country.append(
                                        f'{contact[x]} {contact["post_code"]}')
                                else:
                                    city_state_zip_country.append(f'{contact[x]}')

                        repo['location_html'] = []
                        if 'address_1' in contact:
                            repo['location_html'].append(
                                f'<div class="al-repository-street-address-building">{contact["address_1"]}</div>')
                        if 'address_2' in contact:
                            repo['location_html'].append(
                                f'<div class="al-repository-street-address-address1">{contact["address_2"]}</div>')
                        if city_state_zip_country:
                            repo['location_html'].append(
                                f'<div class="al-repository-street-address-city_state_zip_country">{", ".join(city_state_zip_country)}</div>')
                        repo['location_html'] = ''.join(repo['location_html'])

                        if 'image_url' in repo:
                            repo['thumbnail_url'] = repo['image_url']

                        yaml.safe_dump({
                            self.get_repo_id(repo): {
                                k:repo[k] if k in repo else ""
                                for k in (
                                    'name',
                                    'description',
                                    'contact_html',
                                    'location_html',
                                    'thumbnail_url',
                                    # 'request_types',
                                )
                            },
                        }, file, width=float('inf'))
        else:
            self.log.info(f'File {repos_file_path} is up to date.')


    def task_digital_object(self, repo, digital_object_id):
        digital_object = self.client.get(
            f'{repo["uri"]}/digital_objects/{digital_object_id}',
            params={
                'resolve': [
                    'linked_agents',
                    'subjects',
                    'collection',
                    'repository',
                    'tree',
                ],
            }).json()
        self.log.info(f'Processing digital object ID {digital_object_id}...')
        omeka_uri = self.omeka.upsert(digital_object)
        if omeka_uri:
            self.log.info(f'Omeka item for digital object ID {digital_object_id}: {omeka_uri}.')


    def task_resource(self, repo, resource_id, xml_dir, pdf_dir):
        resource = self.client.get(
            f'{repo["uri"]}/resources/{resource_id}',
            params={
                'resolve': ['classifications', 'classification_terms', 'linked_agents'],
            }).json()

        if "ead_id" not in resource:
            self.log.critical(f'Resource {resource_id} is missing an ead_id.')
        xml_file_path = f'{xml_dir}/{resource["ead_id"]}.xml'

        # replace dots with dashes in EAD ID to avoid issues with Solr
        ead_id = resource['ead_id'].replace('.', '-')
        self.log.info(f'Processing "{ead_id}" (resource ID {resource_id})...')

        if resource['publish'] and not resource['suppressed']:
            xml = self.client.get(
                f'{repo["uri"]}/resource_descriptions/{resource_id}.xml',
                params={
                    'include_unpublished': 'false',
                    'include_daos': 'true',
                    'include_uris': 'true',
                    'numbered_cs': 'true',
                    'ead3': 'false',
                })
            repo_id = self.get_repo_id(repo)

            # add custom XML elements to EAD inside <archdesc level="collection">
            # (record group/subgroup labels and biographical/historical notes)
            if xml.content:
                xml_content = xml.content.decode('utf-8')

                # Add arcuit:creator_id attributes (in a custom namespace) to origination name elements
                # (links creator names in EAD to their corresponding creator records, e.g., in Solr)
                xml_content = self.xml_transform.add_creator_ids_to_ead(xml_content, resource)

                # Get record group and subgroup labels
                rg_label, sg_label = extract_labels(resource)[1:3]

                # Get biographical/historical notes from creator agents
                bioghist_content = self.get_creator_bioghist(resource)

                # Inject all collection metadata using XmlTransformService
                xml_content = self.xml_transform.inject_collection_metadata(
                    xml_content,
                    record_group=rg_label,
                    subgroup=sg_label,
                    bioghist_content=bioghist_content
                )

                xml_content = xml_content.encode('utf-8')
            else:
                xml_content = xml.content

            if not (self.skip_pdf_generation or self.dry_run_aspace):
                pdf_job = self.request_pdf_job(repo['uri'], resource_id)
                if pdf_job > 0:
                    # pdf files pending to create are named created_repoID_jobID_eadID.pdf
                    self.create_symlink(
                        f'{resource["ead_id"]}.pdf',
                        f'{pdf_dir}/created_{repo_id}_{pdf_job}_{resource["ead_id"]}.pdf'
                    )

            # if the EAD ID was updated in ArchivesSpace,
            # delete the previous EAD in ArcLight Solr
            prev_ead_id = self.get_ead_from_symlink(
                f'{xml_dir}/{resource_id}.xml')
            if (prev_ead_id is not None
                    and prev_ead_id != resource['ead_id']):
                self.delete_ead(
                    resource_id,
                    prev_ead_id.replace('.', '-'),  # dashes in Solr
                    f'{xml_dir}/{prev_ead_id}.xml', # dots in filenames
                    f'{pdf_dir}/{prev_ead_id}.pdf')

            os.makedirs(xml_dir, exist_ok=True)
            self.save_file(xml_file_path, xml_content, 'XML')
            self.save_digital_object_mods(repo, resource, xml_content,
                self.get_mods_file_path(xml_file_path))
            self.create_symlink(
                os.path.basename(xml_file_path),
                f'{os.path.dirname(xml_file_path)}/{resource_id}.xml')
            # files pending to index are named created_repoID_resourceID.xml
            self.create_symlink(
                os.path.basename(xml_file_path),
                f'{os.path.dirname(xml_file_path)}/created_{repo_id}_{resource_id}.xml')
        else:
            self.delete_ead(
                resource_id,
                ead_id,
                xml_file_path,
                f'{pdf_dir}/{resource["ead_id"]}.pdf')


    def save_digital_object_mods(self, repo, resource, ead, mods_file_path):
        """
        Save the MODS sidecar Arcuit indexes with the collection's EAD: the
        metadata of the published digital objects linked to the resource or
        to the archival objects in the EAD. Removes the sidecar if there are
        none.
        """
        try:
            archival_object_uris = self.digital_object_mods.archival_object_uris_from_ead(ead)
            digital_objects = self.digital_object_mods.get_published_digital_objects(
                repo['uri'], resource, archival_object_uris)
            mods = self.digital_object_mods.build_mods_collection(digital_objects, resource['uri'])
        except Exception as e:
            # don't index the collection with a previous sidecar, which can
            # list digital objects that have since been unpublished
            self.log.critical(f'Error exporting digital objects of resource {resource["uri"]} to MODS: {e}. The collection will be indexed without digital object metadata.')
            mods = None

        if mods:
            os.makedirs(os.path.dirname(mods_file_path), exist_ok=True)
            return self.save_file(mods_file_path, mods, 'MODS')
        if os.path.isfile(mods_file_path):
            self.delete_file(mods_file_path)
        return True


    def get_digital_objects_from_children(self, repo, modified_since):
        """
        Get the digital objects IDs from the digital object components that have been
        modified since last update in ArchivesSpace.
        """
        digital_objects = set()
        page = 1
        while True:
            digital_object_components = self.client.get(
                f'{repo["uri"]}/digital_object_components',
                params={
                    'page': page,
                    'modified_since': modified_since,
                }
            ).json()

            for digital_object_component in digital_object_components['results']:
                if 'digital_object' in digital_object_component and digital_object_component['digital_object'] is not None:
                    digital_object_id = int(digital_object_component['digital_object']['ref'].split('/')[-1])
                    digital_objects.add(digital_object_id)

            if digital_object_components['last_page'] == page:
                break
            page += 1
        return digital_objects


    def task_repository(self, repo, modified_since, object_type='resources'):
        object_list = self.client.get(f'{repo["uri"]}/{object_type}',
            params={
                'all_ids': True,
                'modified_since': modified_since,
            }
        ).json()
        repo_id = self.get_repo_id(repo)
        if object_type == 'digital_objects':
            # suppressed/deleted digital objects components don't update its
            # parent digital object, so we need to check to get the full list of
            # digital objects that need to be processed
            digital_objects_from_children = self.get_digital_objects_from_children(repo, modified_since)
            object_list = list(set(object_list) | digital_objects_from_children)

        self.log.info(f'Found {len(object_list)} {object_type} in repository ID {repo_id}.')

        # return the repository and its objects (resources or digital objects)
        return (repo, object_list)


    def task_digital_object_collections(self, repo, modified_since,
            deleted_digital_object_uris, resource_ids_by_ead):
        """
        Find the collections to export again because digital objects linked
        to them were modified, unpublished, suppressed or deleted in
        ArchivesSpace since modified_since, so their MODS sidecars are
        updated.

        Changing a digital object doesn't always update the resources it is
        linked to (e.g. publishing it with the publish endpoint, suppressing
        it, or, before ArchivesSpace v3.4.0, saving or deleting one linked to
        an archival object), so the digital objects are traced to the
        collections they are linked to now (their linked instances) and to
        the collections they were indexed with (ArcLight Solr).

        Returns:
            set: Resource IDs
        """
        repo_id = self.get_repo_id(repo)
        digital_object_ids = self.client.get(
            f'{repo["uri"]}/digital_objects',
            params={
                'all_ids': True,
                'modified_since': modified_since,
            }
        ).json()
        self.log.info(f'Found {len(digital_object_ids)} digital objects modified and {len(deleted_digital_object_uris)} deleted in repository ID {repo_id}.')

        digital_objects = self.digital_object_mods.fetch_by_ids(
            repo['uri'], 'digital_objects', digital_object_ids)
        resource_ids = self.digital_object_mods.get_linked_resource_ids(
            repo['uri'], digital_objects)

        digital_object_uris = [f'{repo["uri"]}/digital_objects/{digital_object_id}'
            for digital_object_id in digital_object_ids]
        for ead_id in self.get_eads_with_digital_objects(
                digital_object_uris + list(deleted_digital_object_uris)):
            if ead_id in resource_ids_by_ead:
                resource_ids.add(resource_ids_by_ead[ead_id])
            else:
                self.log.warning(f'Resource of EAD ID {ead_id} not found in ArcFlow. Unable to update its digital objects.')

        if resource_ids:
            # resources deleted since are handled by process_deleted_records
            existing_resource_ids = set(self.client.get(
                f'{repo["uri"]}/resources',
                params={'all_ids': True}
            ).json())
            resource_ids &= existing_resource_ids

        self.log.info(f'Found {len(resource_ids)} resources with digital objects modified or deleted in repository ID {repo_id}.')
        return resource_ids


    def add_digital_object_collections(self, pool, outputs_repositories,
            modified_since, resource_dir):
        """
        Add the collections whose digital objects changed in ArchivesSpace
        since modified_since to the resources to export.

        outputs_repositories: list of (repo, resource IDs) from task_repository

        Returns:
            list: (repo, resource IDs) with the collections added
        """
        deleted_digital_objects = {}
        if self.skip_deleted_record_processing:
            self.log.info('Skipping digital objects deleted in ArchivesSpace (--skip-deleted-record-processing flag set).')
        else:
            for record in self.get_deleted_records(modified_since):
                match = DIGITAL_OBJECT_URI.match(record)
                if match:
                    deleted_digital_objects.setdefault(match.group(1), []).append(record)

        resource_ids_by_ead = self.get_resource_ids_by_ead(resource_dir)
        results = [pool.apply_async(
            self.task_digital_object_collections,
            args=(
                repo,
                modified_since,
                deleted_digital_objects.get(self.get_repo_id(repo), []),
                resource_ids_by_ead))
            for repo, _ in outputs_repositories]

        merged = []
        for (repo, resources), result in zip(outputs_repositories, results):
            added = sorted(result.get() - set(resources))
            if added:
                self.log.info(f'Exporting {len(added)} more resources in repository ID {self.get_repo_id(repo)} to update their digital objects.')
            merged.append((repo, list(resources) + added))
        return merged


    def get_eads_with_digital_objects(self, digital_object_uris, batch_size=50):
        """
        Find the EAD IDs of the collections the digital objects are indexed
        with in ArcLight Solr.
        """
        digital_object_uris = list(dict.fromkeys(digital_object_uris))
        ead_ids = set()
        for start in range(0, len(digital_object_uris), batch_size):
            batch = ' OR '.join(
                f'"{uri}"' for uri in digital_object_uris[start:start + batch_size])
            # ArcLight's default request handler parses q with edismax,
            # whose mm would require most of the URIs to match
            docs = self._execute_solr_query(
                [f'digital_object_uri_ssi:({batch})'], fields=['ead_ssi'],
                params={'defType': 'lucene'})
            for doc in docs:
                ead_id = doc.get('ead_ssi')
                ead_ids.update(ead_id if isinstance(ead_id, list) else [ead_id] if ead_id else [])
        return ead_ids


    def get_resource_ids_by_ead(self, resource_dir):
        """
        Map EAD IDs to resource IDs using the <resource ID>.xml symlinks
        to the EADs in resource_dir.
        """
        resource_ids = {}
        if os.path.isdir(resource_dir):
            for entry in os.scandir(resource_dir):
                match = re.match(r'^(\d+)\.xml$', entry.name)
                if match and entry.is_symlink():
                    ead_id = self.get_ead_from_symlink(entry.path)
                    if ead_id:
                        resource_ids[ead_id] = int(match.group(1))
        return resource_ids


    def task_pdf(self, pdf_symlink):
        pdf_dir, repo_id, job_id, ead_id = pdf_symlink.split('_')
        #remove the last part of the path to get the pdf_dir
        pdf_dir = '/'.join(pdf_dir.split('/')[:-1])

        repo_uri = f'/repositories/{repo_id}'
        while True:
            job_status = self.client.get(
                f'{repo_uri}/jobs/{job_id}').json().get('status', '')

            if job_status in ('completed', 'canceled', 'failed'):
                if job_status == 'completed':
                    file_id = self.client.get(
                        f'{repo_uri}/jobs/{job_id}/output_files').json()[0]

                    pdf = self.client.get(
                        f'{repo_uri}/jobs/{job_id}/output_files/{file_id}')
                elif job_status in ('canceled', 'failed'):
                    self.log.error(f'ArchivesSpace {self.job_type}_{job_id} {job_status}.')
                    pdf = None

                if hasattr(pdf, 'content'):
                    pdf_content = pdf.content
                else:
                    pdf_content = b''   # empty PDF file

                os.makedirs(pdf_dir, exist_ok=True)
                self.save_file(f'{pdf_dir}/{ead_id}', pdf_content, 'PDF')
                os.replace(pdf_symlink, pdf_symlink.replace('created_', f'{job_status}_'))

                return True

            self.log.info(f'Waiting for ArchivesSpace {self.job_type}_{job_id} to complete... (current status: {job_status})')
            time.sleep(5)


    def process_digital_objects(self, num_processes, modified_since):
        # process digital objects that have been modified in ArchivesSpace since last update
        self.log.info('Fetching digital objects from ArchivesSpace...')

        if self.repository_id is not None:
            repo = self.client.get(f'/repositories/{self.repository_id}')
            repos = [repo.json()] if repo else []
        else:
            repos = self.client.get('repositories').json()

        with (Pool(processes=num_processes) as pool):
            self.last_updated_digital_objects = datetime.fromtimestamp(int(time.time()), timezone.utc)
            # Tasks for processing repositories for digital objects
            results_repositories = [pool.apply_async(
                self.task_repository,
                args=(repo, modified_since, 'digital_objects'))
                for repo in repos]
            # Collect outputs from repository tasks
            outputs_repositories = [r.get() for r in results_repositories]

            # Tasks for processing digital objects
            results_digital_objects = [pool.apply_async(
                self.task_digital_object, 
                args=(repo, digital_object_id)) 
                for repo, digital_objects in outputs_repositories for digital_object_id in digital_objects]
            # Wait for digital objects tasks to complete
            for r in results_digital_objects:
                r.get()


    def process_collections(self, num_processes, modified_since):
        """
        Update EADs in ArcLight with the latest data from resources in
        ArchivesSpace.
        """
        xml_dir = f'{self.arclight_dir}/public/xml'
        resource_dir = f'{xml_dir}/resources'
        pdf_dir = f'{self.arclight_dir}/public/pdf'

        # process resources that have been modified in ArchivesSpace since last update
        self.log.info('Fetching resources from ArchivesSpace...')

        if self.repository_id is not None:
            repo = self.client.get(f'/repositories/{self.repository_id}')
            repos = [repo.json()] if repo else []
            repo_wildcard = self.repository_id
        else:
            repos = self.client.get('repositories').json()
            repo_wildcard = '*'

        with (Pool(processes=num_processes) as pool):
            # taken before listing changes so that records modified while
            # this run lists them are picked up again by the next run
            run_started = datetime.fromtimestamp(int(time.time()), timezone.utc)
            # Tasks for processing repositories for resources
            results_repositories = [pool.apply_async(
                self.task_repository,
                args=(repo, modified_since, 'resources'))
                for repo in repos]
            # Collect outputs from repository tasks
            outputs_repositories = [r.get() for r in results_repositories]

            if not self.skip_resource_processing:
                self.last_updated_collections = run_started
                if modified_since > 0:
                    outputs_repositories = self.add_digital_object_collections(
                        pool, outputs_repositories, modified_since, resource_dir)
                # Tasks for processing resources
                results_resources = [pool.apply_async(
                    self.task_resource,
                    args=(repo, resource_id, resource_dir, pdf_dir))
                    for repo, resources in outputs_repositories for resource_id in resources]
                # Wait for resource tasks to complete
                for r in results_resources:
                    r.get()
            else:
                self.log.info('Skipping processing of resources (--skip-resource-processing flag set).')

            has_indexed_any = False
            if not self.skip_collection_indexing:
                results_indexing = [pool.apply_async(
                    self.index_collections,
                    args=(self.get_repo_id(repo), resource_dir))
                    for repo in repos]
                # Wait for indexing tasks to complete
                for r in results_indexing:
                    if r.get() and not has_indexed_any:
                        has_indexed_any = True
                if has_indexed_any:
                    # commit after all indexing tasks are done to optimize performance
                    results_commit = pool.apply_async(self.commit_arclight_solr)
            else:
                self.log.info('Skipping indexing of collections (--skip-collection-indexing flag set).')

            if not self.skip_pdf_generation:
                # Tasks for processing PDFs
                results_pdf = [pool.apply_async(
                    self.task_pdf,
                    args=(pdf_entry.path,))
                    for pdf_entry in os.scandir(pdf_dir) if pdf_entry.is_symlink() and re.match(rf'created_{repo_wildcard}_.*\.pdf', pdf_entry.name)]
                # Wait for PDF tasks to complete
                for r in results_pdf:
                    r.get()
            else:
                self.log.info('Skipping PDF generation (--skip-pdf-generation flag set).')

            if not self.skip_collection_indexing and has_indexed_any:
                # Wait commit to complete
                results_commit.get()

        return


    def get_deleted_records(self, modified_since):
        """
        Get the URIs of the records deleted in ArchivesSpace since
        modified_since from the delete-feed-restricted endpoint.
        """
        page = 1
        while True:
            deleted_records = self.client.get(
                '/delete-feed-restricted',
                params={
                    'page': page,
                    'modified_since': modified_since,
                }
            ).json()
            yield from deleted_records['results']

            if deleted_records['last_page'] == page:
                break
            page += 1


    def process_deleted_records(self, modified_since_scope):
        """
        Process records deleted in ArchivesSpace since the last run.

        modified_since_scope: dict with keys 'collections', 'creators', 'digital_objects' 
            and values with the corresponding last_updated timestamp.
            Determines which record types are checked for deletion and which 
            timestamp is used as the lower bound for the delete-feed-restricted query.
        """
        if self.skip_deleted_record_processing:
            self.log.info('Skipping processing of records deleted in ArchivesSpace. (--skip-deleted-record-processing flag set)')
            return

        xml_dir = f'{self.arclight_dir}/public/xml'
        resource_dir = f'{xml_dir}/resources'
        agent_dir = f'{xml_dir}/agents'
        pdf_dir = f'{self.arclight_dir}/public/pdf'

        # Determine the scope and modified_since timestamp for the delete-feed-restricted
        # query based on the provided modified_since_scope
        if len(modified_since_scope) > 1:
            scope = 'all'
            modified_since = min(modified_since_scope.values())
        else:
            scope, modified_since = next(iter(modified_since_scope.items())) 

        object_pattern = r'^/repositories/(?P<repo_id>\d+)/(?P<object_type>resources|digital_objects)/(?P<record_id>\d+)$'
        agent_pattern = r'^/agents/(?P<agent_type>people|corporate_entities|families)/(?P<record_id>\d+)$'

        repos = None

        for record in self.get_deleted_records(modified_since):
            object_match = re.match(object_pattern, record)
            agent_match = re.match(agent_pattern, record)

            if object_match and scope in ('collections', 'digital_objects','all'):
                object_id = object_match.group('record_id')
                object_type = object_match.group('object_type')
                if object_type == 'resources' and scope in ('collections', 'all'):
                    self.log.info(f'Processing deleted resource ID {object_id}...')
                    symlink_path = f'{resource_dir}/{object_id}.xml'
                    ead_id = self.get_ead_from_symlink(symlink_path)
                    if ead_id:
                        self.delete_ead(
                            object_id,
                            ead_id.replace('.', '-'),  # dashes in Solr
                            f'{resource_dir}/{ead_id}.xml',  # dots in filenames
                            f'{pdf_dir}/{ead_id}.pdf')
                    else:
                        self.log.error(f'Symlink {symlink_path} not found. Unable to delete the associated EAD from ArcLight Solr.')
                elif object_type == 'digital_objects' and scope in ('digital_objects', 'all'):
                    still_exists = False
                    if repos is None:
                        repos = self.client.get('repositories').json()

                    for repo in repos:
                        object = self.client.get(f'{repo["uri"]}/digital_objects/{object_id}').json()
                        if 'error' not in object:
                            still_exists = True
                            break

                    if still_exists:
                        self.log.info(f'Skipping deletion for digital object ID {object_id} as it still exists or was transferred...')
                    else:
                        self.log.info(f'Processing deleted digital object ID {object_id}...')
                        self.omeka.delete(record, soft_delete=True)

            if agent_match and scope in ('creators', 'all'):
                agent_type = agent_match.group('agent_type')
                agent_id = agent_match.group('record_id')
                self.log.info(f'Processing deleted agent ID {agent_id}...')
                file_path = f'{agent_dir}/creator_{agent_type}_{agent_id}.xml'
                agent_solr_id = f'creator_{agent_type}_{agent_id}'
                self.delete_creator(file_path, agent_solr_id)


    def index_collections(self, repo_id, xml_dir):
        """Index collection XML files to Solr using traject."""
        try:
            # Get arclight traject config path
            result_show = subprocess.run(
                ['bundle', 'show', 'arclight'],
                capture_output=True,
                text=True,
                cwd=self.arclight_dir
            )
            arclight_path = result_show.stdout.strip() if result_show.returncode == 0 else ''

            if not arclight_path:
                self.log.critical(f'Could not find arclight gem path')
                return False

            traject_config = f'{arclight_path}/lib/arclight/traject/ead2_config.rb'

            batch = 0
            has_indexed_any = False
            while True:
                xml_files = []
                for xml_file in os.scandir(xml_dir):
                    if (xml_file.is_symlink()
                            and xml_file.name.startswith(f'created_{repo_id}_')):
                        xml_files.append(xml_file.path)
                        if len(xml_files) >= self.collection_batch_size:
                            break

                if len(xml_files) > 0:
                    batch += 1
                    self.log.info(f'Indexing batch {batch} with {len(xml_files)} pending resources in repository ID {repo_id} to ArcLight Solr...')
                else:
                    return has_indexed_any  # exit the loop if no pending resources are found

                cmd = [
                    'bundle', 'exec', 'traject',
                    '-u', self.solr_url,
                    '-s', f'processing_thread_pool={self.processing_thread_pool}',
                    '-s', f'solr_writer.thread_pool={self.solr_writer_thread_pool}',
                    '-s', f'solr_writer.batch_size={self.collection_batch_size}',
                    '-s', 'solr_writer.commit_on_close=false',
                    # read by arcuit's EAD config to index the MODS sidecars
                    '-s', f'arcuit.digital_objects_dir={os.path.abspath(xml_dir)}/digital_objects',
                    '-i', 'xml',
                    '-c', traject_config,
                ]
                if self.ead_extra_config:
                    cmd.extend(['-c', self.ead_extra_config])
                cmd.extend(xml_files)

                env = os.environ.copy()
                env['REPOSITORY_ID'] = str(repo_id)

                result = subprocess.run(
                    cmd,
                    cwd=self.arclight_dir,
                    env=env,
                    stderr=subprocess.PIPE,
                )

                if result.returncode != 0:
                    self.log.critical(f'Failed to index batch {batch} with {len(xml_files)} pending resources in repository ID {repo_id} to ArcLight Solr. Return code: {result.returncode}')
                    if result.stderr:
                        self.log.critical(result.stderr.decode("utf-8"))
                        break
                else:
                    self.log.info(f'Finished indexing batch {batch} with {len(xml_files)} pending resources in repository ID {repo_id} to ArcLight Solr.')
                    for xml_file in xml_files:
                       os.replace(xml_file, xml_file.replace('created_', 'completed_'))
                    if not has_indexed_any:
                        has_indexed_any = True
        except subprocess.CalledProcessError as e:
            self.log.critical(f'Error indexing batch {batch} with {len(xml_files)} pending resources in repository ID {repo_id} to ArcLight Solr: {e}')


    def get_creator_bioghist(self, resource):
        """
        Get biographical/historical notes from creator agents linked to the resource.
        Returns nested bioghist elements for each creator, or None if no creator agents have notes.
        Each bioghist element includes the creator name in a head element and an id attribute.
        """
        bioghist_elements = []

        if 'linked_agents' not in resource:
            return None

        # Process linked_agents in order to maintain consistency with origination order
        for linked_agent in resource['linked_agents']:
            # Only process agents with 'creator' role
            if linked_agent.get('role') == 'creator':
                agent_ref = linked_agent.get('ref')
                if agent_ref:
                    bioghist_data = self.agent_service.get_agent_bioghist_data(
                        agent_ref)
                    if bioghist_data:
                        bioghist_xml = self.xml_transform.build_bioghist_element(
                            bioghist_data['agent_name'],
                            bioghist_data['persistent_id'],
                            bioghist_data['paragraphs']
                        )
                        bioghist_elements.append(bioghist_xml)

        if bioghist_elements:
            # Return the agent bioghist elements (unwrapped)
            # The caller will decide whether to wrap them based on whether
            # an existing bioghist element exists
            return '\n'.join(bioghist_elements)
        return None

    def _get_target_agent_criteria(self, modified_since=0):
        """
        Defines the Solr query criteria for "target" agents.
        These are agents we want to process.
        """
        criteria = [
            "linked_agent_roles:creator",
            "system_generated:false",
            "is_user:false",
#             "is_repo_agent:false",
        ]

        # Add time filter if applicable
        if modified_since > 0 and not self.force_update:
            mtime_utc = datetime.fromtimestamp(modified_since, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            criteria.append(f"system_mtime:[{mtime_utc} TO *]")

        return criteria

    def _get_nontarget_agent_criteria(self, modified_since=0):
        """
        Defines the Solr query criteria for "non-target" (excluded) agents.
        This is the logical inverse of the target criteria.
        """
        # The core logic for what makes an agent a "target"
        target_logic = " AND ".join([
            "linked_agent_roles:creator",
            "system_generated:false",
            "is_user:false",
#             "is_repo_agent:false",
        ])

        # We find non-targets by negating the entire block of target logic
        criteria = [f"NOT ({target_logic})"]

        # We still apply the time filter to the overall query
        if modified_since > 0 and not self.force_update:
            mtime_utc = datetime.fromtimestamp(modified_since, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            criteria.append(f"system_mtime:[{mtime_utc} TO *]")

        return criteria

    def _execute_solr_query(self, query_parts, solr_url=None, fields=['id'], params=None):
        """
        A generic function to execute a query against the Solr index.

        Args:
            query_parts (list): A list of strings that will be joined with " AND ".
            fields (list): A list of Solr fields to return in the response.
            params (dict): Additional Solr request parameters, e.g. defType.

        Returns:
            list: A list of dictionaries, where each dictionary contains the requested fields.
                  Returns an empty list on failure.
        """
        if not query_parts:
            self.log.error("Cannot execute Solr query with empty criteria.")
            return []

        if not solr_url:
            solr_url = self.solr_url

        query_string = " AND ".join(query_parts)
        self.log.info(f"Executing Solr query: {query_string}")

        try:
            # First, get the total count of matching documents
            count_params = {'q': query_string, 'rows': 0, 'wt': 'json', **(params or {})}
            count_response = requests.get(f'{solr_url}/select', params=count_params)
            self.log.info(f"  [Solr Count Request]: {count_response.request.url}")

            count_response.raise_for_status()
            num_found = count_response.json()['response']['numFound']

            if num_found == 0:
                return [] # No need to query again if nothing was found

            # Now, fetch the actual data for the documents
            data_params = {
                'q': query_string,
                'rows': num_found,  # Use the exact count to fetch all results
                'fl': ','.join(fields), # Join field list into a comma-separated string
                'wt': 'json',
                **(params or {}),
            }
            response = requests.get(f'{solr_url}/select', params=data_params)
            response.raise_for_status()
            # Log the exact URL for the data request
            self.log.info(f"  [Solr Data Request]: {response.request.url}")

            return response.json()['response']['docs']

        except requests.exceptions.RequestException as e:
            self.log.critical(f"Failed to execute Solr query: {e}")
            self.log.critical(f"  Failed query string: {query_string}")
            return []

    def get_all_agents(self, agent_types=None, modified_since=0):
        """
        Fetch target agent URIs from the Solr index and log non-target agents.
        """
        if agent_types is None:
            agent_types = ['agent_person', 'agent_corporate_entity', 'agent_family']

        if self.force_update:
            modified_since = 0
        self.log.info('Fetching agent data from Solr...')

        # Base criteria for all queries in this function
        base_criteria = [f"primary_type:({' OR '.join(agent_types)})"]

        # Get and log the non-target agents
        nontarget_criteria = base_criteria + self._get_nontarget_agent_criteria(modified_since)
        excluded_docs = self._execute_solr_query(nontarget_criteria,self.aspace_solr_url, fields=['id'])
        if excluded_docs:
            excluded_ids = [doc['id'] for doc in excluded_docs]
            self.log.info(f"  Found {len(excluded_ids)} non-target (excluded) agents.")
            # Optional: Log the actual IDs if the list isn't too long
            # for agent_id in excluded_ids:
            #     self.log.debug(f"    - Excluded: {agent_id}")

        # Get and return the target agents
        target_criteria = base_criteria + self._get_target_agent_criteria(modified_since)
        self.log.info('Target Criteria:')
        target_docs = self._execute_solr_query(target_criteria, self.aspace_solr_url, fields=['id'])

        target_agents = [doc['id'] for doc in target_docs]
        self.log.info(f"  Found {len(target_agents)} target agents to process.")

        return target_agents

    # Creator records come from the aspace-eac-cpf-2 ArchivesSpace plugin, not
    # from ArchivesSpace's /archival_contexts EAC-CPF 2010 export, which reverses
    # hierarchical and temporal relationships and includes unpublished notes and
    # records (UIUCLibrary/arclight#88).
    EAC_CPF_PLUGIN_URL = 'https://github.com/UIUCLibrary/aspace-eac-cpf-2'

    @staticmethod
    def eac_cpf_endpoint(agent_type, agent_id):
        return f'/agents/{agent_type}/{agent_id}/eac_cpf_2.xml'

    @staticmethod
    def _is_unknown_route(response):
        """ArchivesSpace answers a route it does not have with this 404."""
        try:
            return response.json().get('error') == 'Sinatra::NotFound'
        except ValueError:
            return False

    def eac_cpf_plugin_installed(self):
        """
        Check that ArchivesSpace serves EAC-CPF 2.0. Without the plugin every
        creator request is a 404, which must not be mistaken for every agent
        being unpublished.
        """
        response = self.client.get(self.eac_cpf_endpoint('people', 0))
        if response.status_code == 404 and self._is_unknown_route(response):
            self.log.critical(
                'ArchivesSpace has no EAC-CPF 2.0 endpoint. Install the aspace-eac-cpf-2 plugin '
                f'({self.EAC_CPF_PLUGIN_URL}) and add it to AppConfig[:plugins]. Skipping creators.')
            return False
        return True

    def task_agent(self, agent_uri, agents_dir):
        """
        Process a single agent and save its creator record as EAC-CPF 2.0 XML.

        An agent the plugin answers with 404 is unpublished or deleted, so its
        creator record is removed from Solr and disk.

        Args:
            agent_uri: Agent URI from ArchivesSpace (e.g., '/agents/corporate_entities/123')
            agents_dir: Directory to save agent XML files

        Returns:
            str: Creator document ID if successful, None otherwise
        """

        try:
            # URI format: /agents/{agent_type}/{id}
            parts = agent_uri.strip('/').split('/')
            if len(parts) != 3 or parts[0] != 'agents':
                self.log.error(f'Invalid agent URI format: {agent_uri}')
                return None

            agent_type = parts[1]  # e.g., 'corporate_entities', 'people', 'families'
            agent_id = parts[2]
            creator_id = f'creator_{agent_type}_{agent_id}'
            filename = f'{agents_dir}/{creator_id}.xml'

            eac_cpf_endpoint = self.eac_cpf_endpoint(agent_type, agent_id)
            self.log.debug(f'Fetching EAC-CPF 2.0 from: {eac_cpf_endpoint}')
            response = self.client.get(eac_cpf_endpoint)

            if response.status_code == 404 and not self._is_unknown_route(response):
                self.log.info(f'{agent_uri} is not published; removing creator record {creator_id}')
                self.delete_creator(filename, creator_id)
                return None

            if response.status_code != 200:
                self.log.error(f'Failed to fetch EAC-CPF for {agent_uri}: HTTP {response.status_code}')
                return None

            eac_cpf_xml = response.text

            if self.xml_transform.validate_eac_cpf_xml(eac_cpf_xml, agent_uri) is None:
                self.log.error(f'Invalid EAC-CPF XML for {agent_uri}, skipping')
                return None

            os.makedirs(agents_dir, exist_ok=True)
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(eac_cpf_xml)

            self.log.info(f'Created creator document: {creator_id}')
            return creator_id

        except Exception as e:
            self.log.critical(f'Error processing agent {agent_uri}: {e}')
            import traceback
            self.log.critical(traceback.format_exc())
            return None

    def process_creators(self, num_processes, modified_since):
        """
        Process creator agents and generate standalone creator documents.

        Returns:
            list: List of created creator document IDs
        """

        xml_dir = f'{self.arclight_dir}/public/xml'
        agents_dir = f'{xml_dir}/agents'

        self.log.info(f'Processing creator agents...')

        self.last_updated_creators = datetime.fromtimestamp(int(time.time()), timezone.utc)
        # Get agents to process
        agents = self.get_all_agents(modified_since=modified_since)

        with Pool(processes=num_processes) as pool:
            # Process agents in parallel
            results_agents = [pool.apply_async(
                self.task_agent,
                args=(agent_uri_item, agents_dir))
                for agent_uri_item in agents]

            creator_ids = [r.get() for r in results_agents]
            creator_ids = [cid for cid in creator_ids if cid is not None]

        self.log.info(f'Created {len(creator_ids)} creator documents.')

        # NOTE: Collection links are NOT added to creator XML files.
        # Instead, linking is handled via Solr using the persistent_id field:
        # - Creator bioghist has persistent_id as the 'id' attribute
        # - Collection EADs reference creators via bioghist with persistent_id
        # - Solr indexes both, allowing queries to link them
        # This avoids the expensive operation of scanning all resources to build a linkage map.

        # Index creators to Solr (if not skipped)
        if not self.skip_creator_indexing and creator_ids:
            self.log.info(f'Indexing {len(creator_ids)} creator records to Solr...')
            traject_config = self.find_eac_cpf_config()
            if traject_config:
                self.log.info(f'Using traject config: {traject_config}')
                indexed = self.index_creators(agents_dir, creator_ids, self.creator_batch_size)
                self.log.info(f'Creator indexing complete: {indexed}/{len(creator_ids)} indexed')
            else:
                self.log.warning(f'Skipping creator indexing (traject config not found)')
                self.log.info(f'To index manually:')
                self.log.info(f'  cd {self.arclight_dir}')
                self.log.info(f'  bundle exec traject -u {self.solr_url} -i xml \\')
                self.log.info(f'    -c /path/to/arcuit-gem/traject_config_eac_cpf.rb \\')
                self.log.info(f'    {agents_dir}/*.xml')
        elif self.skip_creator_indexing:
            self.log.info(f'Skipping creator indexing (--skip-creator-indexing flag set)')

        return creator_ids


    EAC_CPF_2_NAMESPACE = 'https://archivists.org/ns/eac/v2'

    def _reads_eac_cpf_2(self, traject_config):
        """
        Whether a traject config reads EAC-CPF 2.0. Arcuit keeps the namespace
        in a helper next to the config, so the config's directory is searched.
        A config for EAC-CPF 2010 does not fail on 2.0 records: it indexes
        them with empty titles, so it has to be caught before it runs.
        """
        config_dir = os.path.dirname(traject_config)
        candidates = [traject_config] + sorted(
            os.path.join(config_dir, f) for f in os.listdir(config_dir) if f.endswith('.rb'))
        for path in candidates:
            try:
                with open(path, encoding='utf-8') as f:
                    if self.EAC_CPF_2_NAMESPACE in f.read():
                        return True
            except OSError:
                continue
        return False

    def find_eac_cpf_config(self):
        """
        Find the traject config for creator indexing.

        Search order:
        1. lib/arcuit/traject/eac_cpf_config.rb in the arcuit gem the Arclight app bundles
        2. example_traject_config_eac_cpf.rb in arcflow root
        3. Fail

        A config is only used if it reads EAC-CPF 2.0, the format the
        aspace-eac-cpf-2 plugin exports.

        Returns:
           str: Path to traject config, or None if not found
        """
        self.log.info('Searching for eac_cpf_config.rb...')
        checked = []

        # Try 1: the arcuit gem the Arclight app uses
        try:
            result_show = subprocess.run(
                ['bundle', 'show', 'arcuit'],
                capture_output=True,
                text=True,
                cwd=self.arclight_dir
            )
            arcuit_dir = result_show.stdout.strip()
            if result_show.returncode != 0 or not arcuit_dir:
                self.log.error(f'`bundle show arcuit` failed in {self.arclight_dir}: {result_show.stderr.strip()}')
            else:
                checked.append(os.path.join(arcuit_dir, 'lib', 'arcuit', 'traject', 'eac_cpf_config.rb'))
        except FileNotFoundError:
            self.log.critical(
                '`bundle` is not on the PATH, so the arcuit gem cannot be found. Run arcflow in a login '
                'shell for the Arclight user, as cron does: '
                f"su - <user> -c 'cd {self.arclight_dir} && python3.12 ../arcflow/arcflow/main.py ...'")

        # Try 2: the example file in arcflow root
        arcflow_package_dir = os.path.dirname(os.path.abspath(__file__))
        arcflow_repo_root = os.path.dirname(arcflow_package_dir)
        checked.append(os.path.join(arcflow_repo_root, 'example_traject_config_eac_cpf.rb'))

        for traject_config in checked:
            if not os.path.exists(traject_config):
                continue
            if not self._reads_eac_cpf_2(traject_config):
                self.log.critical(
                    f'✗ {traject_config} does not read EAC-CPF 2.0. Creator records come from the '
                    'aspace-eac-cpf-2 plugin; update the arcuit gem (UIUCLibrary/arcuit#149 or later).')
                continue
            self.log.info(f'✓ Using traject config: {traject_config}')
            return traject_config

        self.log.critical('✗ Could not find an EAC-CPF 2.0 eac_cpf_config.rb')
        for traject_config in checked:
            self.log.critical(f'  Checked: {traject_config}')
        return None

    def index_creators(self, agents_dir, creator_ids, batch_size=100):
        """
        Index creator XML files to Solr using traject.

        Args:
            agents_dir: Directory containing creator XML files
            creator_ids: List of creator IDs to index
            batch_size: Number of files to index per traject call (default: 100)

        Returns:
            int: Number of successfully indexed creators
        """
        traject_config = self.find_eac_cpf_config()
        if not traject_config:
            return 0

        indexed_count = 0
        failed_count = 0

        # Process in batches to avoid command line length limits
        total_batches = math.ceil(len(creator_ids) / batch_size)
        for i in range(0, len(creator_ids), batch_size):
            batch = creator_ids[i:i+batch_size]
            batch_num = (i // batch_size) + 1

            # Build list of XML files for this batch
            xml_files = [f'{agents_dir}/{cid}.xml' for cid in batch]

            # Filter to only existing files
            existing_files = [f for f in xml_files if os.path.exists(f)]

            if not existing_files:
                self.log.warning(f'  Batch {batch_num}/{total_batches}: No files found, skipping')
                continue

            try:
                cmd = [
                    'bundle', 'exec', 'traject',
                    '-u', self.solr_url,
                    '-s', f'processing_thread_pool={self.processing_thread_pool}',
                    '-s', f'solr_writer.thread_pool={self.solr_writer_thread_pool}',
                    '-s', f'solr_writer.batch_size={batch_size}',
                    '-s', 'solr_writer.commit_on_close=false',
                    '-i', 'xml',
                    '-c', traject_config,
                ] + existing_files

                self.log.info(f'  Indexing batch {batch_num}/{total_batches}: {len(existing_files)} files')

                result = subprocess.run(
                    cmd,
                    cwd=self.arclight_dir,
                    stderr=subprocess.PIPE,
                    timeout=300  # 5 minute timeout per batch
                )

                if result.returncode == 0:
                    indexed_count += len(existing_files)
                    self.log.info(f'  Successfully indexed {len(existing_files)} creators')
                else:
                    failed_count += len(existing_files)
                    self.log.critical(f'  Traject failed with exit code {result.returncode}')
                    if result.stderr:
                        self.log.critical(f'  STDERR: {result.stderr.decode("utf-8")}')

            except subprocess.TimeoutExpired:
                self.log.critical(f'  Traject timed out for batch {batch_num}/{total_batches}')
                failed_count += len(existing_files)
            except Exception as e:
                self.log.critical(f'  Error indexing batch {batch_num}/{total_batches}: {e}')
                failed_count += len(existing_files)

        self.commit_arclight_solr()

        if failed_count > 0:
            self.log.warning(f'Creator indexing completed with errors: {indexed_count} succeeded, {failed_count} failed')

        return indexed_count


    def get_repo_id(self, repo):
        """
        Get the repository ID from the repository URI.
        """
        return repo['uri'].split('/')[-1]


    def get_ead_id_from_file(self, xml_file_path):
        """
        Get the EAD ID from the XML file.
        """
        ead_id = None
        # parse the file to get the ead_id
        if os.path.isfile(xml_file_path):
            ead = parse(xml_file_path)
            for event, node in ead:
                if event == START_ELEMENT and node.tagName == 'eadid':
                    ead.expandNode(node)
                    ead_id = node.firstChild.nodeValue
                    break

        return ead_id


    def get_ead_from_symlink(self, symlink_path):
        """
        Get the EAD ID from the symlink file.
        """
        ead_id = None
        if os.path.isfile(symlink_path):
            real_path = os.path.realpath(symlink_path)
            ead_id = os.path.splitext(os.path.basename(real_path))[0]

        return ead_id


    def get_mods_file_path(self, xml_file_path):
        """
        Get the path of the digital object MODS sidecar for an EAD file:
        <xml dir>/digital_objects/<ead_id>.mods.xml
        """
        xml_dir, xml_file_name = os.path.split(xml_file_path)
        ead_id = os.path.splitext(xml_file_name)[0]
        return f'{xml_dir}/digital_objects/{ead_id}.mods.xml'


    def request_pdf_job(self, repo_uri, resource_id):
        job = self.client.post(
            f'{repo_uri}/jobs',
            json={
                'job': {
                    'source': f'{repo_uri}/resources/{resource_id}',
                    'jsonmodel_type': self.job_type,
                    'job_type': self.job_type,
                    'include_unpublished': False,
                }
            }
        ).json()
        self.log.info(f'{job["status"]} ArchivesSpace {self.job_type}_{job["id"]} for resource ID {resource_id}.')
        return job["id"]


    def save_file(self, file_path, content, label):
        try:
            with open(file_path, 'wb') as file:
                file.write(content)
                self.log.info(f'Saved {label} file {file_path}.')
                return True
        except Exception as e:
            self.log.critical(f'Error writing to {label} file {file_path}: {e}')
            return False


    def create_symlink(self, target_path, symlink_path):
        try:
            os.symlink(target_path, symlink_path)
            self.log.info(f'Created symlink {symlink_path} -> {target_path}.')
            return True
        except FileExistsError as e:
            self.log.info(e)
            return False

    def commit_arclight_solr(self):
        self.log.info('Committing changes to ArcLight Solr...')
        try:
            response = requests.get(
                f'{self.solr_url}/update?commit=true&openSearcher=true')
            if response.status_code == 200:
                self.log.info('Finished committing changes to ArcLight Solr.')
                return True
            else:
                self.log.critical(f'Failed to commit changes to ArcLight Solr. Status code: {response.status_code}')
                return False
        except requests.exceptions.RequestException as e:
            self.log.critical(f'Error committing changes to ArcLight Solr: {e}')
            return False

    def delete_arclight_solr_record(self, solr_record_id):
        try:
            response = requests.post(
                f'{self.solr_url}/update?commit=true',
                json={'delete': {'id': solr_record_id}},
            )
            if response.status_code == 200:
                self.log.info(f'Deleted Solr record {solr_record_id}. from ArcLight Solr')
                return True
            else:
                self.log.error(
                    f'Failed to delete Solr record {solr_record_id} from Arclight Solr. Status code: {response.status_code}')
                return False
        except requests.exceptions.RequestException as e:
            self.log.critical(f'Error deleting Solr record {solr_record_id} from ArcLight Solr: {e}')

    def delete_file(self, file_path):
        try:
            os.remove(file_path)
            self.log.info(f'Deleted file {file_path}.')
        except FileNotFoundError:
            self.log.error(f'File {file_path} not found.')

    def delete_ead(self, resource_id, ead_id, xml_file_path, pdf_file_path):
        # delete from solr
        deleted_solr_record = self.delete_arclight_solr_record(ead_id)
        if deleted_solr_record:
            self.delete_file(pdf_file_path)
            self.delete_file(xml_file_path)
            # most collections have no digital object sidecar
            mods_file_path = self.get_mods_file_path(xml_file_path)
            if os.path.isfile(mods_file_path):
                self.delete_file(mods_file_path)
            # delete symlink if exists
            symlink_path = f'{os.path.dirname(xml_file_path)}/{resource_id}.xml'
            self.delete_file(symlink_path)

    def delete_creator(self, file_path, solr_id):
        deleted_solr_record = self.delete_arclight_solr_record(solr_id)
        if deleted_solr_record:
            self.delete_file(file_path)

    def save_config_file(self, scope):
        """
        Save the last updated timestamps to the .arcflow.state.yml file.
        Each type (collections, creators, digital_objects) has its own timestamp so they
        can be run independently without overwriting each other's state.

        scope: 'collections', 'creators', 'digital_objects' or 'all'
            Determines which timestamps are updated based on which record types are in scope.
        """
        if self.skip_timestamp_update:
            self.log.info('Skipping update of .arcflow.state.yml state file. (--skip-timestamp-update flag set)')
            return

        try:
            # Preserve timestamps for record types not processed in this run
            try:
                with open(self.arcflow_state_file_path, 'r') as file:
                    config = yaml.safe_load(file) or {}
            except FileNotFoundError:
                config = {}
            config.pop('last_updated', None)  # remove legacy single key if present

            if scope in ('collections', 'all'):
                config['last_updated_collections'] = self.last_updated_collections.strftime('%Y-%m-%dT%H:%M:%S%z')
            if scope in ('creators', 'all'):
                config['last_updated_creators'] = self.last_updated_creators.strftime('%Y-%m-%dT%H:%M:%S%z')
            if scope in ('digital_objects', 'all'):
                config['last_updated_digital_objects'] = self.last_updated_digital_objects.strftime('%Y-%m-%dT%H:%M:%S%z')

            with open(self.arcflow_state_file_path, 'w') as file:
                yaml.dump(config, file)
                self.log.info(f'Saved file .arcflow.state.yml.')
        except Exception as e:
            self.log.error(f'Error writing to file .arcflow.state.yml: {e}')

        # disable Archon integration if it was enabled for a single run
        if (hasattr(self, 'use_archon') and self.use_archon == 2):
            try:
                with open(self.arcflow_config_file_path, 'r') as file:
                    lines = file.readlines()
                with open(self.arcflow_config_file_path, 'w') as file:
                    for line in lines:
                        if re.match(r'^\s*use_archon\s*:', line):
                            file.write('use_archon: 0\n')
                        else:
                            file.write(line)
                    self.log.info(f'Updated file .arcflow.config.yml.')
            except Exception as e:
                self.log.error(f'Error writing to file .arcflow.config.yml: {e}')

    def run_digital_objects(self, modified_since, num_processes):
        """
        Teardown (if force_update or first run), and process digital objects.
        """
        if self.force_update or modified_since <= 0:
            modified_since = 0
            self.log.info('Deleting all digital objects from Omeka...')
            self.omeka.delete_all(soft_delete=True) # soft delete to allow for potential recovery if something goes wrong
        self.process_digital_objects(num_processes, modified_since)

    def run_collections(self, modified_since, num_processes):
        """
        Teardown (if force_update or first run), set up directories, and
        process collection EADs.
        """
        xml_dir = f'{self.arclight_dir}/public/xml'
        resource_dir = f'{xml_dir}/resources'
        pdf_dir = f'{self.arclight_dir}/public/pdf'

        if self.force_update or modified_since <= 0:
            modified_since = 0

            # Delete only collection records from Solr so that creator records
            # remain intact when collections are rebuilt independently.
            # Standard query parser: '*:* AND NOT is_creator:true' matches all
            # documents except those flagged as creators.
            try:
                response = requests.post(
                    f'{self.solr_url}/update?commit=true',
                    json={'delete': {'query': '*:* AND NOT is_creator:true'}},
                )
                if response.status_code == 200:
                    self.log.info('Deleted all collection records from ArcLight Solr.')
                    for dir_path, dir_name in [(resource_dir, 'XMLs'), (pdf_dir, 'PDFs')]:
                        try:
                            shutil.rmtree(dir_path)
                            self.log.info(f'Deleted {dir_name} directory {dir_path}.')
                        except Exception as e:
                            self.log.error(f'Error deleting {dir_name} directory "{dir_path}": {e}')
                else:
                    self.log.error(f'Failed to delete collection records from ArcLight Solr. Status code: {response.status_code}')
            except requests.exceptions.RequestException as e:
                self.log.error(f'Error deleting collection records from ArcLight Solr: {e}')

        os.makedirs(resource_dir, exist_ok=True)
        os.makedirs(pdf_dir, exist_ok=True)
        self.process_collections(num_processes, modified_since)


    def creators_ready(self):
        """
        Whether creator records can be fetched and indexed: the
        aspace-eac-cpf-2 plugin answers, and (unless indexing is skipped) an
        EAC-CPF 2.0 traject config can be found.
        """
        if not self.eac_cpf_plugin_installed():
            return False
        if self.skip_creator_indexing:
            return True
        return self.find_eac_cpf_config() is not None

    def run_creators(self, modified_since, num_processes):
        """
        Teardown (if force_update or first run), set up directories, and
        process creator agents.
        """
        xml_dir = f'{self.arclight_dir}/public/xml'
        agents_dir = f'{xml_dir}/agents'

        # Check everything creators need before deleting anything: a failure
        # after the teardown below leaves Arclight with no creator records.
        if not self.creators_ready():
            self.log.critical('Creator records left as they are.')
            return

        if self.force_update or modified_since <= 0:
            modified_since = 0

            # Delete only creator records from Solr (collections are handled separately).
            try:
                response = requests.post(
                    f'{self.solr_url}/update?commit=true',
                    json={'delete': {'query': 'is_creator:true'}},
                )
                if response.status_code == 200:
                    self.log.info('Deleted all creator records from ArcLight Solr.')
                    try:
                        shutil.rmtree(agents_dir)
                        self.log.info(f'Deleted agents directory {agents_dir}.')
                    except Exception as e:
                        self.log.error(f'Error deleting agents directory "{agents_dir}": {e}')
                else:
                    self.log.error(f'Failed to delete creator records from ArcLight Solr. Status code: {response.status_code}')
            except requests.exceptions.RequestException as e:
                self.log.error(f'Error deleting creator records from ArcLight Solr: {e}')

        os.makedirs(agents_dir, exist_ok=True)
        self.process_creators(num_processes, modified_since)


    def run_all(self, modified_since_scope):
        """
        Run all record-type workflows.
        Updates repository metadata, then runs all record-type workflows in parallel.
        This is the default execution path. When new record-type workflows
        are introduced, add them here.
        """
        self.update_repositories()

        # Digital objects need to be processed before collections because they 
        # modify the EADs with links to digital objects, and we want those links 
        # to be present when collections are indexed.
        self.run_digital_objects(modified_since_scope['digital_objects'], self.max_processes)

        # Make sure that the combined sum of num_processes across all parallel 
        # workflows does not exceed max_processes:
        # 1 process for creators is an empirically derived ratio based on
        # typical processing times, amount of memory and CPU power of the
        # server. Adjust as needed based on your environment and data.
        workflows = [
            (self.run_collections, modified_since_scope['collections'], (self.max_processes-1)),
            (self.run_creators, modified_since_scope['creators'], 1)
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(workflows)) as executor:
            self.log.info('Running collections and creators in parallel...')
            futures = [executor.submit(workflow, modified_since, num_processes) for workflow, modified_since, num_processes in workflows]
            concurrent.futures.wait(futures)
            exceptions = []
            for future in futures:
                exc = future.exception()
                if exc is not None:
                    self.log.critical(f'Workflow failed: {exc}')
                    exceptions.append(exc)
            if exceptions:
                # Raise the first exception to signal overall failure and prevent
                # downstream deleted-record processing and config timestamp updates.
                raise exceptions[0]
    def run(self):
        """
        Run the ArcFlow process.
        """
        self.log.info(f'ArcFlow process started (PID: {self.pid}).')

        modified_since_scope = {}
        if self.collections_only:
            modified_since_scope['collections'] = int(self.last_updated_collections.timestamp())
            self.run_collections(modified_since_scope['collections'], self.max_processes)
        elif self.digital_objects_only:
            modified_since_scope['digital_objects'] = int(self.last_updated_digital_objects.timestamp())
            self.run_digital_objects(modified_since_scope['digital_objects'], self.max_processes)
        elif self.agents_only:
            modified_since_scope['creators'] = int(self.last_updated_creators.timestamp())
            self.run_creators(modified_since_scope['creators'], self.max_processes)
        else:
            modified_since_scope = {
                'collections': int(self.last_updated_collections.timestamp()),
                'creators': int(self.last_updated_creators.timestamp()),
                'digital_objects': int(self.last_updated_digital_objects.timestamp())
            }
            self.run_all(modified_since_scope)

        # Skip deleted record processing on force_update or
        # if modified_since for the relevant scope(s) is 0 or negative, 
        # which indicates a first run (nothing has been indexed yet).
        if self.force_update or all(t <= 0 for t in modified_since_scope.values()):
            self.log.info('Skipping processing of records deleted in ArchivesSpace.')
        else:
            self.process_deleted_records(modified_since_scope)

        self.save_config_file('all' if len(modified_since_scope) > 1 else next(iter(modified_since_scope.keys())))
        self.log.info(f'ArcFlow process completed (PID: {self.pid}). Elapsed time: {time.strftime("%H:%M:%S", time.gmtime(int(time.time()) - self.start_time))}.')
        # if errors file is not empty send an email alert with the errors
        if os.path.isfile(error_log_file) and os.path.getsize(error_log_file) > 0:
            with open(error_log_file, 'r') as f:
                errors = f.read()
            subject = f'ArcFlow process completed with critical errors (PID: {self.pid})'
            body = f'Critical errors occurred in the last ArcFlow run. Please see details below for more information. Resolve the reported issues to avoid possible data integrity impacts. Once resolved, delete /opt/arclight/arcflow/logs/error.log in the server (or rename it if you want to keep a record of past errors) so ArcFlow can resume normal operation.\n\nDetails:\n{errors}'
            self.log.info(f'Critical errors occurred. Sending email alert to {self.email_to}')
            if not self._sendmail(self.email_from, self.email_to, subject, body):
                self.log.error(f'Failed to send email to {self.email_to}.')
            else:
                self.log.info(f'Email sent to {self.email_to} with critical errors.')


    def _sendmail(self, from_address, to_address, subject, body):
        """
        Send an email using the sendmail command.

        Args:
            from_address (str): The sender's email address.
            to_address (str): The recipient's email address (use space-separated list for multiple recipients).
            subject (str): The subject of the email.
            body (str): The body of the email.

        Returns:
            bool: True if the email was sent successfully, False otherwise.
        """
        try:
            # Prepare the email content
            email_content = f"From: {from_address}\nTo: {to_address}\nSubject: {subject}\n\n{body}"

            # Use subprocess to call sendmail
            process = subprocess.Popen(
                ['sendmail', to_address],
                stdin=subprocess.PIPE,
                text=True
            )
            process.communicate(email_content)

            if process.returncode == 0:
                return True
            else:
                return False
        except Exception as e:
            self.log.error(f'Error sending email: {e}')
            return False


def main():
    parser = argparse.ArgumentParser(description='ArcFlow')
    parser.add_argument(
        '--force-update',
        action='store_true',
        help='Force update of data',)
    parser.add_argument(
        '--ead-extra-config',
        default='',
        help='Path to extra Traject EAD configuration file',)
    parser.add_argument(
        '--agents-only',
        action='store_true',
        help='Process only agent records',)
    parser.add_argument(
        '--collections-only',
        action='store_true',
        help='Process only collections',)
    parser.add_argument(
        '--digital-objects-only',
        action='store_true',
        help='Process only digital objects',)
    parser.add_argument(
        '--skip-creator-indexing',
        action='store_true',
        help='Generate creator XML files but skip Solr indexing',)
    parser.add_argument(
        '--skip-pdf-generation',
        action='store_true',
        help='Skip PDF generation and related job processing (useful for testing)',)
    parser.add_argument(
        '--repository-id',
        type=int,
        default=None,
        help='Process only resources from the specified repository ID (useful for testing)',)
    parser.add_argument(
        '--skip-deleted-record-processing',
        action='store_true',
        help='Skip processing of records deleted in ArchivesSpace (useful for testing)',)
    parser.add_argument(
        '--skip-timestamp-update',
        action='store_true',
        help='Skip updating last updated timestamps in .arcflow.state.yml (useful for testing)',)
    parser.add_argument(
        '--skip-resource-processing',
        action='store_true',
        help='Skip processing of collection EADs (useful for testing)',)
    parser.add_argument(
        '--skip-collection-indexing',
        action='store_true',
        help='Skip Solr indexing of collection records (useful for testing)',)
    parser.add_argument(
        '--dry-run-aspace',
        action='store_true',
        help='Run the process without making any changes or triggering any jobs in ArchivesSpace (for testing purposes)',)
    args = parser.parse_args()

    # Validate mutually exclusive flags
    if sum([args.agents_only, args.collections_only, args.digital_objects_only]) > 1:
        parser.error('Cannot use more than one of --agents-only, --collections-only, or --digital-objects-only')

    arcflow = ArcFlow(
        ead_extra_config=args.ead_extra_config,
        force_update=args.force_update,
        agents_only=args.agents_only,
        collections_only=args.collections_only,
        digital_objects_only=args.digital_objects_only,
        skip_creator_indexing=args.skip_creator_indexing,
        skip_pdf_generation=args.skip_pdf_generation,
        repository_id=args.repository_id,
        skip_deleted_record_processing=args.skip_deleted_record_processing,
        skip_timestamp_update=args.skip_timestamp_update,
        skip_resource_processing=args.skip_resource_processing,
        skip_collection_indexing=args.skip_collection_indexing,
        dry_run_aspace=args.dry_run_aspace,)
    arcflow.run()


if __name__ == '__main__':
    main()